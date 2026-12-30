use super::*;
use axum::{
    Json, Router,
    http::StatusCode,
    routing::{get, post},
};
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use tokio::sync::Barrier;

struct Fixture {
    backend: Backend,
    server: tokio::task::JoinHandle<()>,
    refreshes: Arc<AtomicUsize>,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        self.server.abort();
        let _ = std::fs::remove_dir_all(self.backend.path.parent().unwrap());
    }
}

impl Fixture {
    async fn new(app: Router, refresh_status: StatusCode, lifetime: f64, refresh: &str) -> Self {
        let refreshes = Arc::new(AtomicUsize::new(0));
        let calls = refreshes.clone();
        let app = app.route("/oauth/refreshToken", post(move |headers: HeaderMap| async move {
            calls.fetch_add(1, Ordering::SeqCst);
            assert_eq!(headers["x-refresh-token"], "renew");
            (refresh_status, Json(json!({"data":{"access_token":"fresh","refresh_token":"rotated","expires_in":3600}})))
        }));
        let (mut backend, server) = authorization_tests::mock(app).await;
        let base = backend.w3["api_base"].clone();
        backend.w3["inference_base"] = base.clone();
        backend.w3["promptcenter_base"] = base;
        backend.w3["agent_id"] = "fixture".into();
        backend.w3["region"] = "green".into();
        backend.path = std::env::temp_dir()
            .join(uid("gateway-session-"))
            .join("session.json");
        storage::save(
            &backend.path,
            &json!({"account":"user","access_token":"old","refresh_token":refresh,
            "expires":now()+lifetime,"department":"dept","region":"green"}),
        )
        .unwrap();
        let state = backend.state.get_mut();
        state.rows = vec![json!({"id":"demo"})];
        state.checked = now();
        Self {
            backend,
            server,
            refreshes,
        }
    }

    async fn chat(&self) -> Result<reqwest::Response> {
        let mut body = json!({"model":"demo","messages":[{"role":"user","content":"hi"}]});
        self.backend
            .completion(
                &mut body,
                "chat",
                Some("c34e8862-8c6a-49a2-bc06-aa98e71cbe24"),
            )
            .await
    }
}

#[tokio::test]
async fn parallel_401s_share_refresh_and_preserve_request() {
    let seen = Arc::new(Mutex::new(Vec::new()));
    let records = seen.clone();
    let barrier = Arc::new(Barrier::new(3));
    let app = Router::new().route(
        "/api/v2/chat/completions",
        post(move |headers: HeaderMap, body: String| {
            let barrier = barrier.clone();
            let records = records.clone();
            async move {
                let stale = headers["x-auth-token"] == "old";
                records.lock().await.push((headers, body));
                if stale {
                    barrier.wait().await;
                    StatusCode::UNAUTHORIZED
                } else {
                    StatusCode::OK
                }
            }
        }),
    );
    let f = Fixture::new(app, StatusCode::OK, 3600., "renew").await;
    tokio::time::timeout(Duration::from_secs(5), async {
        tokio::try_join!(f.chat(), f.chat(), f.chat()).unwrap();
    })
    .await
    .unwrap();
    assert_eq!(f.refreshes.load(Ordering::SeqCst), 1);
    let saved = storage::load(&f.backend.path).unwrap();
    assert_eq!(saved["refresh_token"], "rotated");
    assert_eq!(saved["department"], "dept");
    assert_eq!(saved["region"], "green");
    let requests = seen.lock().await;
    assert_eq!(requests.len(), 6);
    for (old, body) in &requests[..3] {
        let (new, replay) = requests[3..]
            .iter()
            .find(|(h, _)| h["x-snap-traceid"] == old["x-snap-traceid"])
            .unwrap();
        assert_eq!(new["x-auth-token"], "fresh");
        assert_eq!(new["x-session-id"], old["x-session-id"]);
        assert_ne!(new["x-snap-span-id"], old["x-snap-span-id"]);
        assert_eq!(body, replay);
    }
}

#[tokio::test]
async fn catalog_recovers_once_and_403_does_not_refresh() {
    let app = Router::new()
        .route(
            "/v1/agent-center/agents/detail",
            get(|h: HeaderMap| async move {
                let status = if h["x-auth-token"] == "old" {
                    StatusCode::UNAUTHORIZED
                } else {
                    StatusCode::OK
                };
                (
                    status,
                    Json(json!({"gpts":{"models":[{"model_alias":"demo","model_parameters":{}}]}})),
                )
            }),
        )
        .route(
            "/api/v2/chat/completions",
            post(|| async { StatusCode::FORBIDDEN }),
        );
    let f = Fixture::new(app, StatusCode::OK, 3600., "renew").await;
    assert_eq!(f.backend.models(true).await.unwrap()[0]["id"], "demo");
    assert_eq!(f.chat().await.unwrap_err().status, 403);
    assert_eq!(f.refreshes.load(Ordering::SeqCst), 1);
}

#[tokio::test]
async fn persistent_401_stops_after_one_replay() {
    let count = Arc::new(AtomicUsize::new(0));
    let calls = count.clone();
    let app = Router::new().route(
        "/api/v2/chat/completions",
        post(move || async move {
            calls.fetch_add(1, Ordering::SeqCst);
            StatusCode::UNAUTHORIZED
        }),
    );
    let f = Fixture::new(app, StatusCode::OK, 3600., "renew").await;
    assert_eq!(f.chat().await.unwrap_err().status, 401);
    assert_eq!(count.load(Ordering::SeqCst), 2);
    assert_eq!(f.refreshes.load(Ordering::SeqCst), 1);
}

#[tokio::test]
async fn failed_proactive_refresh_keeps_valid_session_and_backs_off() {
    let f = Fixture::new(
        Router::new(),
        StatusCode::SERVICE_UNAVAILABLE,
        120.,
        "renew",
    )
    .await;
    let original = std::fs::read(&f.backend.path).unwrap();
    let (a, b) = tokio::try_join!(f.backend.access(), f.backend.access()).unwrap();
    assert_eq!(a["access_token"], "old");
    assert_eq!(a, b);
    f.backend.state.lock().await.session.as_mut().unwrap()["expires"] = 1.into();
    assert_eq!(f.backend.access().await.unwrap_err().status, 503);
    assert_eq!(f.refreshes.load(Ordering::SeqCst), 1);
    assert_eq!(std::fs::read(&f.backend.path).unwrap(), original);
}

#[tokio::test]
async fn password_session_uses_full_lifetime() {
    let f = Fixture::new(Router::new(), StatusCode::OK, 120., "").await;
    assert_eq!(f.backend.access().await.unwrap()["access_token"], "old");
    f.backend.state.lock().await.session.as_mut().unwrap()["expires"] = 1.into();
    assert_eq!(f.backend.access().await.unwrap_err().code, "login_required");
    assert_eq!(f.refreshes.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn rejected_refresh_requires_login_without_erasing_session() {
    let app = Router::new().route(
        "/api/v2/chat/completions",
        post(|| async { StatusCode::UNAUTHORIZED }),
    );
    let f = Fixture::new(app, StatusCode::UNAUTHORIZED, 3600., "renew").await;
    let original = std::fs::read(&f.backend.path).unwrap();
    for _ in 0..2 {
        let err = f.chat().await.unwrap_err();
        assert_eq!(err.status, 401);
        assert_eq!(err.code, "login_required");
    }
    assert_eq!(f.refreshes.load(Ordering::SeqCst), 1);
    assert_eq!(std::fs::read(&f.backend.path).unwrap(), original);
}
