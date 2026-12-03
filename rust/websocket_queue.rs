use std::{future::poll_fn, task::Poll};

use terrane_int_support::Int;
use tokio::sync::mpsc::{error::TrySendError, Sender};

use crate::{TerraneSharedCell, WebsocketInbox};

/// Tokio's bounded channel has no force-send. Serialize exactly the full check,
/// eviction, and replacement with receiver polling; revisit when Terrane has
/// runtime-sized bounded channels with synchronous, non-waiting policy sends.
pub(crate) fn try_send(
    sender: &Sender<String>,
    inbox: &TerraneSharedCell<WebsocketInbox>,
    drop_oldest: bool,
    text: &str,
) -> bool {
    if !drop_oldest {
        // Preserve the default fast path: no receiver lock or rejected text allocation.
        return sender.try_reserve().is_ok_and(|permit| {
            permit.send(text.to_owned());
            true
        });
    }

    let mut inbox = inbox.lock().expect("websocket inbox lock poisoned");
    let permit = match sender.try_reserve() {
        Ok(permit) => permit,
        Err(TrySendError::Closed(())) => return false,
        Err(TrySendError::Full(())) => {
            // This endpoint is the sole sender; every reserve and send for this
            // policy runs under this guard, as does receiving. Full therefore
            // means queued text, not an outstanding permit, and try_recv
            // releases one slot synchronously for this sender alone.
            inbox
                .receiver
                .as_mut()
                .expect("full websocket queue has a receiver")
                .try_recv()
                .expect("full websocket queue has a message");
            inbox.evictions = &inbox.evictions + &Int::from(1_i128);
            sender.try_reserve().expect("eviction freed a queue slot")
        }
    };
    permit.send(text.to_owned());
    true
}

/// Poll the same Tokio receiver directly in the socket's select. A pending
/// poll consumes nothing, and no receiver ownership or guard crosses an await.
/// Replace when Terrane can await this shared receiver without holding its
/// guard while pending (the producer must be able to evict in that interval).
pub(crate) async fn receive(inbox: &TerraneSharedCell<WebsocketInbox>) -> Option<String> {
    poll_fn(|cx| {
        let mut inbox = inbox.lock().expect("websocket inbox lock poisoned");
        match inbox.receiver.as_mut() {
            Some(receiver) => receiver.poll_recv(cx),
            None => Poll::Ready(None),
        }
    })
    .await
}
