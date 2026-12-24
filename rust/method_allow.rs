//! Axum synthesizes Allow after all Router layers return. Wrap the service, not
//! its handlers, until MethodRouter merges deduplicate implicit HEAD as well.
//! MapResponse's native function-item type cannot be named in Terrane's service
//! generics. Keep it inferred here rather than boxing every response future.
use axum::response::Response;
use http::{StatusCode, header::ALLOW};
use tower::util::MapResponse;

pub fn service<S>(inner: S) -> MapResponse<S, impl Fn(Response) -> Response + Clone> {
    MapResponse::new(inner, unique_head)
}

fn unique_head(mut response: Response) -> Response {
    if response.status() != StatusCode::METHOD_NOT_ALLOWED {
        return response;
    }
    let Some(allow) = response.headers_mut().get_mut(ALLOW) else {
        return response;
    };

    // GET is the only registration which also advertises another method.
    // Match whole, case-sensitive tokens and leave an already unique field alone.
    let bytes = allow.as_bytes();
    let methods = bytes.split(|&b| b == b',');
    let mut heads = methods
        .clone()
        .filter(|token| token.trim_ascii() == b"HEAD");
    if heads.nth(1).is_none() {
        return response;
    }
    let mut kept = Vec::with_capacity(bytes.len());
    let mut seen_head = false;
    for method in methods {
        if method.trim_ascii() == b"HEAD" && std::mem::replace(&mut seen_head, true) {
            continue;
        }
        if !kept.is_empty() {
            kept.push(b',');
        }
        kept.extend_from_slice(method);
    }
    *allow = http::HeaderValue::try_from(kept).expect("subsequence of a valid Allow field");
    response
}
