//! rustls key material stays entirely on this side of the boundary. The native
//! config, handshake future and generation subscription must be selected together;
//! move this to source when authored module types can be stored in Terrane fields
//! and projected futures can participate in the pinned HTTP shutdown worker.

use crate::shutdown_serving::Transport;
use aws_lc_rs::{
    digest::{SHA256, SHA384, SHA512},
    signature::{EcdsaCurve, EcdsaSignatureFormat, EcdsaVerificationAlgorithm, UnparsedPublicKey},
};
use http::Extensions;
use sha2::{Digest, Sha256};
use std::{
    future::Future,
    io,
    sync::{Arc, Mutex},
};
use tokio::{
    net::{TcpListener, TcpStream},
    sync::watch,
};
use tokio_rustls::{
    TlsAcceptor,
    rustls::{
        ServerConfig,
        crypto::aws_lc_rs::default_provider,
        pki_types::{
            CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer, ServerName, pem::PemObject,
        },
    },
    server::TlsStream,
};
use x509_parser::{
    certificate::X509Certificate,
    error::X509Error,
    oid_registry::{
        OID_EC_P256, OID_KEY_TYPE_EC_PUBLIC_KEY, OID_NIST_EC_P384, OID_NIST_EC_P521,
        OID_SIG_ECDSA_WITH_SHA256, OID_SIG_ECDSA_WITH_SHA384, OID_SIG_ECDSA_WITH_SHA512,
    },
    parse_x509_certificate,
};

struct Identity {
    acceptor: TlsAcceptor,
    fingerprint: String,
}

impl Identity {
    fn new(
        chain: Vec<CertificateDer<'static>>,
        key: PrivateKeyDer<'static>,
    ) -> Result<Self, String> {
        let fingerprint = validate_chain(&chain)?;
        let mut config = ServerConfig::builder_with_provider(default_provider().into())
            .with_safe_default_protocol_versions()
            .and_then(|builder| builder.with_no_client_auth().with_single_cert(chain, key))
            .map_err(|err| format!("invalid HTTPS certificate or private key: {err}"))?;
        config.alpn_protocols = vec![b"h2".to_vec(), b"http/1.1".to_vec()];
        Ok(Self {
            acceptor: TlsAcceptor::from(Arc::new(config)),
            fingerprint,
        })
    }

    fn generate(name: &str) -> Result<Self, String> {
        ServerName::try_from(name).map_err(|_| "expected a DNS name or IP address for HTTPS")?;
        let generated = rcgen::generate_simple_self_signed(vec![name.to_owned()])
            .map_err(|err| format!("could not generate HTTPS identity: {err}"))?;
        let key = PrivatePkcs8KeyDer::from(generated.signing_key.serialize_der());
        Self::new(vec![generated.cert.into()], key.into())
    }
}

// Validate the supplied links, not a trust store: the final issuer may be
// omitted and clients must independently verify the name and trust anchor.
fn validate_chain(chain: &[CertificateDer<'_>]) -> Result<String, String> {
    let mut parsed = chain.iter().map(|der| {
        let (rest, cert) =
            parse_x509_certificate(der.as_ref()).map_err(|_| "malformed HTTPS certificate")?;
        if !rest.is_empty() || !cert.validity().is_valid() {
            return Err("invalid or out-of-date HTTPS certificate");
        }
        Ok(cert)
    });
    let mut child = parsed.next().ok_or("empty HTTPS certificate chain")??;
    let digest = Sha256::digest(child.public_key().raw);
    for issuer in parsed {
        let issuer = issuer?;
        if !issuer.is_ca() || child.issuer() != issuer.subject() {
            return Err("expected a leaf-first HTTPS certificate chain".into());
        }
        verify_chain_signature(&child, &issuer)?;
        child = issuer;
    }
    Ok(format!("spki-sha256-v1:{digest:x}"))
}

fn verify_chain_signature(
    child: &X509Certificate<'_>,
    issuer: &X509Certificate<'_>,
) -> Result<(), String> {
    let signature = &child.signature_algorithm;
    let key = issuer.public_key();
    if *signature != child.tbs_certificate.signature || child.signature_value.unused_bits != 0 {
        return Err("invalid HTTPS certificate chain signature parameters".into());
    }

    // x509-parser's verifier only handles a subset of ECDSA. X.509 specifies
    // the digest on the child and the curve on the issuer, independently.
    let digest = if signature.algorithm == OID_SIG_ECDSA_WITH_SHA256 {
        &SHA256
    } else if signature.algorithm == OID_SIG_ECDSA_WITH_SHA384 {
        &SHA384
    } else if signature.algorithm == OID_SIG_ECDSA_WITH_SHA512 {
        &SHA512
    } else {
        return child.verify_signature(Some(key)).map_err(|err| match err {
            X509Error::SignatureUnsupportedAlgorithm => format!(
                "unsupported HTTPS certificate chain signature algorithm {}",
                signature.algorithm
            ),
            _ => "invalid HTTPS certificate chain signature".into(),
        });
    };
    if signature.parameters.is_some()
        || key.algorithm.algorithm != OID_KEY_TYPE_EC_PUBLIC_KEY
        || key.subject_public_key.unused_bits != 0
    {
        return Err("invalid HTTPS certificate chain signature parameters".into());
    }
    let oid = key
        .algorithm
        .parameters
        .as_ref()
        .and_then(|parameters| parameters.as_oid().ok())
        .ok_or("invalid HTTPS certificate issuer EC parameters")?;
    let curve = if oid == OID_EC_P256 {
        EcdsaCurve::P256
    } else if oid == OID_NIST_EC_P384 {
        EcdsaCurve::P384
    } else if oid == OID_NIST_EC_P521 {
        EcdsaCurve::P521
    } else {
        return Err(format!(
            "unsupported HTTPS certificate issuer EC curve {oid}"
        ));
    };
    let algorithm = EcdsaVerificationAlgorithm::get(curve, digest, EcdsaSignatureFormat::ASN1)
        .ok_or("unsupported HTTPS certificate chain signature algorithm")?;
    UnparsedPublicKey::new(algorithm, key.subject_public_key.data.as_ref())
        .verify(
            child.tbs_certificate.as_ref(),
            child.signature_value.data.as_ref(),
        )
        .map_err(|_| "invalid HTTPS certificate chain signature".into())
}

pub struct Snapshot {
    pub address: String,
    pub revision: u64,
    pub fingerprint: String,
}

struct Active {
    address: String,
    revision: u64,
    key: Identity,
    retired: watch::Sender<()>,
}

impl Active {
    fn snapshot(&self) -> Snapshot {
        Snapshot {
            address: self.address.clone(),
            revision: self.revision,
            fingerprint: self.key.fingerprint.clone(),
        }
    }
}

enum Phase {
    Prepared(Identity),
    Serving(Active),
    Closed,
}

struct Control {
    generated: bool,
    rotation: tokio::sync::Mutex<()>,
    phase: Mutex<Phase>,
}

// Extensions is a cloneable, projected type map. This private map holds one
// typed control, never goes on a request, and has no global registration.
fn handle(identity: Identity, generated: bool) -> Extensions {
    let mut handle = Extensions::new();
    handle.insert(Arc::new(Control {
        generated,
        rotation: tokio::sync::Mutex::new(()),
        phase: Mutex::new(Phase::Prepared(identity)),
    }));
    handle
}

fn control(handle: &Extensions) -> &Arc<Control> {
    handle.get().expect("private HTTPS listener handle")
}

pub fn generate(name: &str) -> Result<Extensions, String> {
    Ok(handle(Identity::generate(name)?, true))
}

pub fn load(chain_path: &str, key_path: &str) -> Result<Extensions, String> {
    let chain = CertificateDer::pem_file_iter(chain_path)
        .and_then(|certs| certs.collect::<Result<Vec<_>, _>>())
        .map_err(|err| format!("cannot load HTTPS certificate chain: {err}"))?;
    let key = PrivateKeyDer::from_pem_file(key_path)
        .map_err(|err| format!("cannot load HTTPS private key: {err}"))?;
    Ok(handle(Identity::new(chain, key)?, false))
}

pub fn identity(handle: &Extensions) -> Option<Snapshot> {
    match &*control(handle).phase.lock().unwrap() {
        Phase::Serving(active) => Some(active.snapshot()),
        _ => None,
    }
}

pub async fn rotate(handle: &Extensions, name: &str) -> Result<Snapshot, String> {
    let control = control(handle);
    if !control.generated {
        return Err("cannot rotate an operator-supplied HTTPS identity".into());
    }
    let _rotation = control.rotation.lock().await;
    // Do expensive, fallible work before touching the live acceptor. A new
    // ServerConfig also starts with fresh TLS session resumption state.
    let replacement = Identity::generate(name)?;
    let (snapshot, old) = {
        let mut phase = control.phase.lock().unwrap();
        let Phase::Serving(active) = &mut *phase else {
            return Err("HTTPS listener is not active".into());
        };
        active.revision = active
            .revision
            .checked_add(1)
            .ok_or("HTTPS revision exhausted")?;
        active.key = replacement;
        let old = std::mem::replace(&mut active.retired, watch::channel(()).0);
        (active.snapshot(), old)
    };
    // No new worker can subscribe to the old generation. Its receivers live
    // through the handshake and HTTP future, but not an upgraded session.
    old.send_replace(());
    old.closed().await;
    Ok(snapshot)
}

// The accept loop owns this guard. Its drop closes the control on ordinary
// shutdown and on cancellation, even if the caller retained a handle.
pub struct Serving(Arc<Control>);

pub fn activate(handle: &Extensions, listener: &TcpListener) -> Result<Serving, String> {
    let address = listener
        .local_addr()
        .map_err(|err| err.to_string())?
        .to_string();
    let control = control(handle);
    let mut phase = control.phase.lock().unwrap();
    if !matches!(*phase, Phase::Prepared(_)) {
        return Err("HTTPS listener has already been used".into());
    }
    let Phase::Prepared(key) = std::mem::replace(&mut *phase, Phase::Closed) else {
        unreachable!()
    };
    *phase = Phase::Serving(Active {
        address,
        revision: 1,
        key,
        retired: watch::channel(()).0,
    });
    Ok(Serving(Arc::clone(control)))
}

impl Serving {
    pub fn connect(
        &self,
        stream: TcpStream,
    ) -> Transport<impl Future<Output = io::Result<TlsStream<TcpStream>>> + use<>> {
        let phase = self.0.phase.lock().unwrap();
        let Phase::Serving(active) = &*phase else {
            unreachable!("only the accept loop owns the serving guard")
        };
        let acceptor = active.key.acceptor.clone();
        Transport {
            handshake: async move { acceptor.accept(stream).await },
            retired: self.0.generated.then(|| active.retired.subscribe()),
        }
    }
}

impl Drop for Serving {
    fn drop(&mut self) {
        *self.0.phase.lock().unwrap() = Phase::Closed;
    }
}
