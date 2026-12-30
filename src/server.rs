use crate::{
    backend::Backend,
    console::RequestLog,
    error::{Error, Result, uid},
    output::{Event, Output},
    protocol,
    stream::{self, Chat},
};
use axum::{
    Json, Router,
    body::{Body, Bytes},
    extract::{Request as HttpRequest, State},
    http::{StatusCode, header},
    response::{IntoResponse, Response},
    routing::get,
};
use futures_util::StreamExt;
use serde_json::{Value, json};
use std::{convert::Infallible, sync::Arc, time::Duration};
use tokio::sync::Semaphore;
#[derive(Clone)]
struct App {
    backend: Arc<Backend>,
    slots: Arc<Semaphore>,
    timeout: Duration,
}
fn failure(e: Error, anthropic: bool) -> Response {
    let mut response = (
        StatusCode::from_u16(e.status).unwrap_or(StatusCode::BAD_GATEWAY),
        Json(e.body(anthropic)),
    )
        .into_response();
    if let Some(value) = e.retry_after.and_then(|s| s.parse().ok()) {
        response.headers_mut().insert("retry-after", value);
    }
    response
}
fn encode(event: Event) -> Bytes {
    let prefix = event.0.map(|k| format!("event: {k}\n")).unwrap_or_default();
    format!("{prefix}data: {}\n\n", event.1).into()
}
pub fn router(backend: Arc<Backend>, max_concurrent: usize) -> Result<Router> {
    let timeout = backend.config["request_timeout"].as_f64().unwrap_or(600.);
    if !(0. < timeout && timeout <= 86400.) {
        return Err(Error::bad("Invalid request_timeout"));
    }
    let app = App {
        backend,
        slots: Arc::new(Semaphore::new(max_concurrent)),
        timeout: Duration::from_secs_f64(timeout),
    };
    Ok(Router::new()
        .route("/health", get(|| async { Json(json!({"status":"ok"})) }))
        .route("/v1/models", get(models))
        .route("/codex/models", get(codex))
        .fallback(handler)
        .with_state(app))
}
async fn models(State(app): State<App>) -> Response {
    match app.backend.models(true).await {
        Ok(mut rows) => {
            for m in &mut rows {
                m.as_object_mut().unwrap().remove("modalities");
                m.as_object_mut().unwrap().remove("vision");
                m["type"] = "model".into();
                m["display_name"] = crate::catalog::display_name(m).into();
                m["created_at"] = "1970-01-01T00:00:00Z".into();
            }
            (StatusCode::OK,Json(json!({"object":"list","data":rows,"has_more":false,"first_id":rows.first().map(|v|&v["id"]),"last_id":rows.last().map(|v|&v["id"])}))).into_response()
        }
        Err(e) => {
            tracing::error!("{}", crate::console::error_text(&e));
            failure(e, false)
        }
    }
}
async fn codex(State(app): State<App>) -> Response {
    match app.backend.models(true).await {
        Ok(rows) => Json(crate::catalog::codex(&rows)).into_response(),
        Err(e) => {
            tracing::error!("{}", crate::console::error_text(&e));
            failure(e, false)
        }
    }
}
async fn handler(State(app): State<App>, request: HttpRequest) -> Response {
    let anthropic = request.uri().path().starts_with("/v1/messages");
    let id = uid("")[..8].to_string();
    let started = tokio::time::Instant::now();
    tracing::info!(
        "[{}] 收到请求 {} {}",
        id,
        request.method(),
        request.uri().path()
    );
    let log = Arc::new(RequestLog::new(id, started));
    match tokio::time::timeout(
        app.timeout,
        prepare(app.clone(), request, log.clone(), started),
    )
    .await
    {
        Ok(Ok(response)) => response,
        Ok(Err(e)) => {
            log.error(&e);
            failure(e, anthropic)
        }
        Err(_) => {
            let e = Error::new(504, "request_timeout", "请求等待超过总时限");
            log.error(&e);
            failure(e, anthropic)
        }
    }
}
async fn prepare(
    app: App,
    request: HttpRequest,
    log: Arc<RequestLog>,
    started: tokio::time::Instant,
) -> Result<Response> {
    if request.method() != axum::http::Method::POST {
        return Err(Error::new(404, "not_found_error", "Endpoint not supported"));
    }
    let protocol = match request.uri().path() {
        "/v1/chat/completions" => "chat",
        "/v1/responses" => "responses",
        "/v1/messages" => "messages",
        "/v1/messages/count_tokens" => "count",
        _ => return Err(Error::new(404, "not_found_error", "Endpoint not supported")),
    };
    let mut session = ["x-session-id", "session-id"].iter().find_map(|k| {
        request
            .headers()
            .get(*k)
            .and_then(|v| v.to_str().ok())
            .and_then(|s| uuid::Uuid::parse_str(s).ok())
            .map(|u| u.to_string())
    });
    let bytes = axum::body::to_bytes(request.into_body(), 8 * 1024 * 1024)
        .await
        .map_err(|_| {
            Error::new(
                413,
                "invalid_request_error",
                "Request size must be between 1 byte and 8 MiB",
            )
        })?;
    let raw: Value =
        serde_json::from_slice(&bytes).map_err(|_| Error::bad("Malformed JSON request"))?;
    if protocol == "messages"
        && session.is_none()
        && let Some(s) = raw["metadata"]["user_id"]
            .as_str()
            .filter(|s| s.len() <= 4096)
        && let Ok(v) = serde_json::from_str::<Value>(s)
    {
        session = v["session_id"]
            .as_str()
            .and_then(|s| uuid::Uuid::parse_str(s).ok())
            .map(|u| u.to_string());
    }
    let mut req = protocol::parse(
        if protocol == "count" {
            "messages"
        } else {
            protocol
        },
        raw,
    )?;
    let model = req.model.clone();
    if protocol == "count" {
        let mut counted = json!({});
        for k in ["messages", "tools", "response_format"] {
            if let Some(v) = req.body.get(k) {
                counted[k] = v.clone();
            }
        }
        if req.body["messages"].as_array().is_some_and(|ms| {
            ms.iter().any(|m| {
                m["content"]
                    .as_array()
                    .is_some_and(|a| a.iter().any(|p| p["type"] == "image_url"))
            })
        }) {
            return Err(Error::bad(
                "Image token counting unavailable; only text estimates supported",
            ));
        }
        let count = (serde_json::to_vec(&counted)?.len() as u64).div_ceil(3)
            + 8 * req.body["messages"].as_array().unwrap().len() as u64;
        log.count(count.max(1));
        return Ok((
            [("X-CodeAgent-Token-Count", "estimated-text-utf8-v1")],
            Json(json!({"input_tokens":count.max(1)})),
        )
            .into_response());
    }
    let permit = app.slots.clone().try_acquire_owned().map_err(|_| {
        Error::new(
            429,
            "rate_limit_error",
            "Gateway concurrency limit reached; retry later",
        )
    })?;
    let upstream = app
        .backend
        .completion(&mut req.body, protocol, session.as_deref())
        .await?;
    if protocol == "chat"
        && !req.stream
        && !upstream
            .headers()
            .get("content-type")
            .and_then(|v| v.to_str().ok())
            .unwrap_or("")
            .contains("text/event-stream")
    {
        let bytes = crate::backend::bounded(upstream, 32 * 1024 * 1024).await?;
        let value: Value = serde_json::from_slice(&bytes)
            .map_err(|_| Error::upstream("Malformed upstream JSON"))?;
        if !value["error"].is_null() || value["success"] == false {
            return Err(Error::upstream("Upstream returned an error response"));
        }
        let choices = value["choices"]
            .as_array()
            .ok_or_else(|| Error::upstream("Missing choices"))?;
        let expected = req.body["n"].as_u64().unwrap_or(1) as usize;
        let mut seen = std::collections::HashSet::new();
        for c in choices {
            let i = c["index"].as_u64().unwrap_or(0) as usize;
            if i >= expected
                || !seen.insert(i)
                || !c["message"].is_object()
                || c["finish_reason"].is_null()
            {
                return Err(Error::upstream("Incomplete upstream completion"));
            }
        }
        if seen.len() != expected {
            return Err(Error::upstream("Unexpected number of choices"));
        }
        log.complete(&model);
        return Ok(Json(value).into_response());
    }
    let chunks = stream::chunks(upstream, protocol == "chat");
    let mut chunks = Box::pin(chunks);
    let deadline = started + app.timeout;
    if protocol == "chat" {
        let mut chat = Chat::new(
            req.body["n"].as_u64().unwrap_or(1) as usize,
            req.body["stream_options"]["include_usage"] == true,
        );
        if !req.stream {
            while let Some(chunk) = tokio::time::timeout_at(deadline, chunks.next())
                .await
                .map_err(|_| Error::new(504, "request_timeout", "Request timed out"))?
            {
                chat.chunk(chunk?)?;
            }
            let result = chat.finish()?;
            log.complete(&model);
            return Ok(Json(result).into_response());
        }
        let first = tokio::time::timeout_at(deadline, chunks.next())
            .await
            .map_err(|_| Error::new(504, "request_timeout", "Request timed out"))?
            .ok_or_else(|| Error::upstream("Empty upstream stream"))??;
        let first = chat.chunk(first)?;
        let body = async_stream::stream! {let _permit=permit;for event in first{yield Ok::<_,Infallible>(encode((None,event)));}
        loop{tokio::select!{next=chunks.next()=>{match next{Some(Ok(c))=>match chat.chunk(c){Ok(events)=>{for e in events{yield Ok(encode((None,e)));}},Err(e)=>{log.error(&e);yield Ok(encode((None,e.body(false))));break}},Some(Err(e))=>{log.error(&e);yield Ok(encode((None,e.body(false))));break},None=>{match chat.finish(){Ok(_)=>{log.complete(&model);yield Ok(Bytes::from_static(b"data: [DONE]\n\n"));},Err(e)=>{log.error(&e);yield Ok(encode((None,e.body(false))));}}break}}},_=tokio::time::sleep_until(deadline)=>{let e = Error::new(504,"request_timeout","Request timed out");log.error(&e);yield Ok(encode((None,e.body(false))));break},_=tokio::time::sleep(Duration::from_secs(15))=>yield Ok(Bytes::from_static(b": keep-alive\n\n"))}}};
        return Ok(sse(Body::from_stream(body)));
    }
    let streaming = req.stream;
    let mut output = Output::new(req);
    let start = output.start()?;
    if !streaming {
        while let Some(chunk) = tokio::time::timeout_at(deadline, chunks.next())
            .await
            .map_err(|_| Error::new(504, "request_timeout", "Request timed out"))?
        {
            output.chunk(chunk?)?;
        }
        output.finish()?;
        log.complete(&model);
        return Ok(Json(output.result.unwrap()).into_response());
    }
    let body = async_stream::stream! {let _permit=permit;for e in start{yield Ok::<_,Infallible>(encode(e));}
    loop{tokio::select!{next=chunks.next()=>match next{Some(Ok(c))=>match output.chunk(c){Ok(events)=>{for e in events{yield Ok(encode(e));}},Err(e)=>{log.error(&e);yield Ok(encode(output.failed(&e)));break}},Some(Err(e))=>{log.error(&e);yield Ok(encode(output.failed(&e)));break},None=>{match output.finish(){Ok(events)=>{log.complete(&model);for e in events{yield Ok(encode(e));}},Err(e)=>{log.error(&e);yield Ok(encode(output.failed(&e)));}}break}},_=tokio::time::sleep_until(deadline)=>{let e = Error::new(504,"request_timeout","Request timed out");log.error(&e);yield Ok(encode(output.failed(&e)));break},_=tokio::time::sleep(Duration::from_secs(15))=>yield Ok(Bytes::from_static(b": keep-alive\n\n"))}}
    };
    Ok(sse(Body::from_stream(body)))
}
fn sse(body: Body) -> Response {
    Response::builder()
        .header(header::CONTENT_TYPE, "text/event-stream")
        .header(header::CACHE_CONTROL, "no-cache")
        .body(body)
        .unwrap()
}
