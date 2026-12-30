use crate::{
    catalog,
    error::{Error, Result, now, require, uid},
    mfa, storage,
};
use reqwest::{Client, Url, header::HeaderMap};
use serde_json::{Value, json};
use std::{
    path::{Path, PathBuf},
    time::Duration,
};
use tokio::{sync::Mutex, time::Instant};

const YELLOW: &str = "https://snapengine.cida.cce.prod-szv-y.dragon.tools.huawei.com";
const GREEN: &str = "https://snapengine.cida.cce.prod-szv-g.dragon.tools.huawei.com";

// Authentication responses may echo credentials, including on non-JSON
// errors. Diagnostics must be constructed from local values only.
async fn read_auth_response(response: reqwest::Response, stage: &str) -> Result<Value> {
    let status = response.status().as_u16();
    if !response.status().is_success() {
        return Err(Error::new(
            status,
            "w3_login_error",
            format!("W3 [{stage}] HTTP {status}"),
        ));
    }
    let raw = bounded(response, 2 * 1024 * 1024).await?;
    serde_json::from_slice(&raw).map_err(|_| Error::upstream(format!("W3 [{stage}] Expected JSON")))
}

fn auth_business(payload: Value, stage: &str) -> Result<Value> {
    catalog::business(payload).map_err(|e| {
        Error::new(
            e.status,
            "w3_login_error",
            format!("W3 [{stage}] {}", e.message),
        )
    })
}

// Password SSO may return HTTP 200 with a failed business status. Check
// every status before considering either a second factor or a session.
fn validate_password_response(response: &Value, account: &str) -> Result<mfa::PasswordOutcome> {
    const STATUS_FIELDS: &[&str] = &[
        "success",
        "statusCode",
        "resultCode",
        "retCode",
        "returnCode",
        "errorCode",
        "errCode",
        "code",
    ];
    let mut requires_mfa = false;
    let mut has_mfa_marker = false;
    let mut confirmed = false;
    for part in std::iter::once(response).chain(response.get("data").filter(|v| v.is_object())) {
        if !part.is_object()
            || !part["error"].is_null()
            || STATUS_FIELDS.iter().filter_map(|k| part.get(*k)).any(|v| {
                !(v == true
                    || matches!(v.as_u64(), Some(0 | 1 | 200))
                    || v.as_str().is_some_and(|s| {
                        matches!(
                            s.trim().to_ascii_lowercase().as_str(),
                            "0" | "200" | "true" | "success" | "ok"
                        )
                    }))
            })
        {
            return Err(Error::new(
                401,
                "w3_login_error",
                "W3 [password] 登录被拒绝",
            ));
        }
        let info = &part["accountInfo"];
        for field in ["userAccount", "account"] {
            if let Some(value) = info.get(field).filter(|v| !v.is_null()) {
                require(
                    value
                        .as_str()
                        .is_some_and(|s| s.eq_ignore_ascii_case(account)),
                    "SSO returned different account",
                )?;
            }
        }
        match &info["bifactor"] {
            Value::Null | Value::Bool(false) => (),
            Value::Bool(true) => requires_mfa = true,
            v if v == 1 || v == "1" || v == "true" => requires_mfa = true,
            v if v == 0 || v == "0" || v == "false" => (),
            _ => return Err(Error::upstream("W3 [password] 无法确认二次验证状态")),
        }
        has_mfa_marker |= [&info["mfaKey"], &part["mfaKey"]]
            .iter()
            .any(|v| v.as_str().is_some_and(|s| !s.trim().is_empty()));
        confirmed |= [&part["csKey"], &info["csKey"]]
            .iter()
            .any(|v| v.as_str().is_some_and(|s| !s.trim().is_empty()));
    }
    if requires_mfa {
        if !has_mfa_marker {
            return Err(Error::upstream("W3 [password] MFA 缺少标识"));
        }
        if confirmed {
            return Err(Error::upstream("W3 [password] 登录状态冲突"));
        }
        return Ok(mfa::PasswordOutcome::MfaRequired);
    }
    if !confirmed {
        return Err(Error::upstream("W3 [password] 登录响应缺少成功标志"));
    }
    Ok(mfa::PasswordOutcome::Success)
}

const REFRESH_WINDOW: f64 = 300.;
const REFRESH_COOLDOWN: Duration = Duration::from_secs(30);

struct RefreshAttempt {
    at: Instant,
    forced: bool,
    result: Result<()>,
}

struct State {
    last_refresh: Option<RefreshAttempt>,
    session: Option<Value>,
    region: Option<String>,
    rows: Vec<Value>,
    routes: Value,
    checked: f64,
    agent: Option<(String, f64)>,
}
pub struct Backend {
    pub config: Value,
    pub client: Client,
    w3: Value,
    path: PathBuf,
    state: Mutex<State>,
}
fn endpoint(v: &Value, k: &str) -> String {
    v[k].as_str()
        .unwrap_or("")
        .trim_end_matches('/')
        .to_string()
}
fn host(region: &str) -> &'static str {
    if region == "yellow" { YELLOW } else { GREEN }
}
fn headers(values: Vec<(&str, String)>) -> Result<HeaderMap> {
    let mut h = HeaderMap::new();
    for (k, v) in values {
        h.insert(
            reqwest::header::HeaderName::from_bytes(k.as_bytes())
                .map_err(|_| Error::bad("Invalid header name"))?,
            v.parse().map_err(|_| Error::bad("Invalid header value"))?,
        );
    }
    Ok(h)
}
impl Backend {
    pub fn new(config: Value, dir: &Path) -> Result<Self> {
        require(
            config.get("backend").is_none_or(|v| v == "w3"),
            "Only CodeAgent is supported",
        )?;
        let mut w3 = json!({"login_url":"https://login.huawei.com/login1/rest/hwidcenter/login","auth_base":"https://ssoproxysvr.cd-cloud-ssoproxysvr.szv.dragon.tools.huawei.com/ssoproxysvr","api_base":"https://codeagentcli.rnd.huawei.com/codeAgentPro","client_id":"com.huawei.devmind.codebot.apibot","scope":"1000","scope_resource":"devuc","client_version":"1.2615.01","department":""});
        w3["promptcenter_base"] =
            "https://promptcenter.aims.cce.prod.dragon.tools.huawei.com/PromptCenterService".into();
        if let Some(o) = config["w3"].as_object() {
            w3.as_object_mut().unwrap().extend(o.clone());
        }
        let region = config["region"]
            .as_str()
            .or(w3["region"].as_str())
            .unwrap_or("auto")
            .to_string();
        require(
            matches!(region.as_str(), "auto" | "yellow" | "green"),
            "Invalid region",
        )?;
        require(
            region != "auto" || w3["inference_base"].is_null(),
            "Set explicit region when overriding inference_base",
        )?;
        if region != "auto" && w3["inference_base"].is_null() {
            w3["inference_base"] = host(&region).into();
        }
        w3["region"] = region.into();
        if let Some(id) = w3.get("agent_id") {
            require(
                id.as_str().is_some_and(|s| !s.trim().is_empty()),
                "w3.agent_id must be a non-empty string",
            )?;
        }
        for key in [
            "api_base",
            "auth_base",
            "login_url",
            "inference_base",
            "promptcenter_base",
        ] {
            if key == "inference_base" && w3[key].is_null() {
                continue;
            }
            let url = Url::parse(&endpoint(&w3, key)).map_err(|_| Error::bad("Invalid W3 URL"))?;
            require(
                url.scheme() == "https"
                    && url.host_str().is_some()
                    && url.username().is_empty()
                    && url.password().is_none()
                    && url.query().is_none()
                    && url.fragment().is_none(),
                "W3 endpoints must use HTTPS without credentials or query",
            )?;
        }
        let client = Self::http_client(&config)?.cookie_store(true).build()?;
        Ok(Self {
            config,
            client,
            w3,
            path: dir.join("session.json"),
            state: Mutex::new(State {
                session: None,
                last_refresh: None,
                region: None,
                rows: vec![],
                routes: json!({}),
                checked: 0.,
                agent: None,
            }),
        })
    }
    fn http_client(config: &Value) -> Result<reqwest::ClientBuilder> {
        let timeout = config["timeout"].as_f64().unwrap_or(120.);
        require(
            timeout > 0. && timeout <= 1800.,
            "timeout must be 1..1800 seconds",
        )?;
        let mut b = Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .connect_timeout(Duration::from_secs(15))
            .read_timeout(Duration::from_secs_f64(timeout));
        if config["environment_proxy"] != true {
            b = b.no_proxy();
        }
        if let Some(path) = config["ca_file"].as_str() {
            let pem = std::fs::read(path)?;
            b = b.add_root_certificate(
                reqwest::Certificate::from_pem(&pem).map_err(|_| Error::bad("Invalid CA file"))?,
            );
        }
        Ok(b)
    }

    async fn json(&self, url: &str, body: Option<Value>, h: HeaderMap) -> Result<Value> {
        let mut r = if body.is_some() {
            self.client.post(url)
        } else {
            self.client.get(url)
        };
        r = r.headers(h);
        if let Some(b) = body {
            r = r.json(&b);
        }
        let response = r.send().await?;
        let status = response.status().as_u16();
        let bytes = bounded(response, 2 * 1024 * 1024).await?;
        if !(200..300).contains(&status) {
            return Err(Error::new(
                status,
                "upstream_error",
                format!("Upstream HTTP {status}"),
            ));
        }
        serde_json::from_slice(&bytes).map_err(|_| Error::upstream("Upstream did not return JSON"))
    }
    fn token(&self, payload: Value, account: &str) -> Result<Value> {
        let data = catalog::business(payload)?;
        require(
            data["access_token"].as_str().is_some_and(|s| !s.is_empty()),
            "W3 did not return access token",
        )?;
        let returned = data["userAccount"]
            .as_str()
            .or(data["account"].as_str())
            .unwrap_or(account);
        require(
            returned.eq_ignore_ascii_case(account),
            "W3 returned a different account",
        )?;
        let number = |v: &Value| {
            v.as_f64()
                .or_else(|| v.as_str().and_then(|s| s.parse().ok()))
        };
        let mut expires = number(&data["expires"])
            .or(number(&data["expires_at"]))
            .unwrap_or(now() + number(&data["expires_in"]).unwrap_or(259200.));
        if expires > 1e11 {
            expires /= 1000.;
        }
        require(expires.is_finite(), "Invalid token expiration")?;
        Ok(
            json!({"account":account,"access_token":data["access_token"],"refresh_token":data["refresh_token"].as_str().unwrap_or(""),"expires":expires}),
        )
    }
    async fn refresh_session(&self, session: &Value) -> Result<Value> {
        let refresh = session["refresh_token"]
            .as_str()
            .filter(|s| !s.is_empty())
            .ok_or_else(|| {
                Error::new(
                    401,
                    "login_required",
                    "Session cannot be refreshed; run login again",
                )
            })?;
        let account = session["account"]
            .as_str()
            .ok_or_else(|| Error::bad("Invalid saved account"))?;
        let request = self
            .json(
                &format!("{}/oauth/refreshToken", endpoint(&self.w3, "api_base")),
                Some(json!({})),
                headers(vec![
                    ("x-refresh-token", refresh.into()),
                    ("x-agent-user-account", account.into()),
                ])?,
            )
            .await;
        let payload = match request {
            Err(e) if matches!(e.status, 401 | 403) => {
                return Err(Error::new(
                    401,
                    "login_required",
                    "Session refresh rejected; run login again",
                ));
            }
            result => result?,
        };
        let mut updated = self.token(payload, account)?;
        if updated["expires"].as_f64().unwrap_or_default() <= now() {
            return Err(Error::upstream("Refreshed session already expired"));
        }
        if updated["refresh_token"] == "" {
            updated["refresh_token"] = refresh.into();
        }
        for key in ["department", "region"] {
            if let Some(v) = session.get(key) {
                updated[key] = v.clone();
            }
        }
        storage::save(&self.path, &updated)?;
        Ok(updated)
    }

    // Serialize refreshes with session updates. Share failures too, so a burst
    // of requests cannot repeatedly call an unavailable auth service.
    async fn refresh_locked(&self, state: &mut State, forced: bool) -> Result<()> {
        let session = state
            .session
            .as_ref()
            .expect("session loaded before refresh");
        if let Some(last) = &state.last_refresh {
            // An explicitly rejected refresh credential requires a new login.
            if let Err(e) = &last.result
                && e.code == "login_required"
            {
                return Err(e.clone());
            }
            let still_valid = session["expires"].as_f64().unwrap_or_default() > now();
            let reuse_success = still_valid && (last.forced || !forced);
            if last.at.elapsed() < REFRESH_COOLDOWN && (last.result.is_err() || reuse_success) {
                return last.result.clone();
            }
        }
        let result = tokio::time::timeout(Duration::from_secs(10), self.refresh_session(session))
            .await
            .unwrap_or_else(|_| {
                Err(Error::new(
                    504,
                    "refresh_timeout",
                    "Session refresh timed out",
                ))
            });
        let result = result.map(|updated| {
            state.session = Some(updated);
        });
        if let Err(e) = &result {
            tracing::warn!(status=e.status, code=%e.code, "会话刷新失败，保留已保存的登录状态");
        }
        state.last_refresh = Some(RefreshAttempt {
            at: Instant::now(),
            forced,
            result: result.clone(),
        });
        result
    }

    async fn access_locked(&self, state: &mut State) -> Result<Value> {
        if state.session.is_none() {
            state.session = Some(storage::load(&self.path)?);
        }
        let session = state.session.as_ref().unwrap();
        let expires = session["expires"].as_f64().unwrap_or_default();
        let refreshable = session["refresh_token"]
            .as_str()
            .is_some_and(|s| !s.is_empty());
        if !refreshable && expires <= now() {
            return Err(Error::new(
                401,
                "login_required",
                "Session expired; run login again",
            ));
        }
        if refreshable
            && expires <= now() + REFRESH_WINDOW
            && let Err(e) = self.refresh_locked(state, false).await
            && expires <= now()
        {
            return Err(e);
        }
        Ok(state.session.as_ref().unwrap().clone())
    }

    // Only replace the authentication header. Keep trace, session and request
    // body intact, and never replay a request under another account.
    async fn recover_401(&self, state: &mut State, sent: &mut HeaderMap) -> Result<bool> {
        let session = state
            .session
            .as_ref()
            .ok_or_else(|| Error::new(401, "login_required", "No active session"))?;
        if session["account"].as_str() != sent["x-agent-user-account"].to_str().ok() {
            return Ok(false);
        }
        let rejected = sent["x-auth-token"].to_str().ok();
        if session["access_token"].as_str() == rejected
            || session["expires"].as_f64().unwrap_or_default() <= now()
        {
            self.refresh_locked(state, true).await?;
        }
        let current = state.session.as_ref().unwrap()["access_token"]
            .as_str()
            .ok_or_else(|| Error::upstream("Invalid access token"))?;
        if Some(current) == rejected {
            return Ok(false);
        }
        sent.insert(
            "x-auth-token",
            current
                .parse()
                .map_err(|_| Error::upstream("Invalid access token"))?,
        );
        Ok(true)
    }

    pub async fn maintain_session(&self) {
        loop {
            tokio::time::sleep(Duration::from_secs(60)).await;
            // Use the same expiry and cooldown checks as an incoming request.
            let _ = self.access().await;
        }
    }

    pub async fn access(&self) -> Result<Value> {
        self.access_locked(&mut *self.state.lock().await).await
    }
    async fn region(&self, state: &mut State) -> Result<String> {
        let explicit = self.w3["region"].as_str().unwrap_or("auto");
        if explicit != "auto" {
            state.region = Some(explicit.into());
            return Ok(endpoint(&self.w3, "inference_base"));
        }
        if let Some(r) = state
            .session
            .as_ref()
            .and_then(|v| v["region"].as_str())
            .filter(|s| matches!(*s, "yellow" | "green"))
        {
            state.region = Some(r.into());
        }
        if let Some(r) = &state.region {
            return Ok(host(r).into());
        }
        for r in ["yellow", "green"] {
            let u = Url::parse(host(r)).unwrap();
            if tokio::time::timeout(
                Duration::from_secs(2),
                tokio::net::TcpStream::connect((u.host_str().unwrap(), 443)),
            )
            .await
            .is_ok_and(|v| v.is_ok())
            {
                state.region = Some(r.into());
                return Ok(host(r).into());
            }
        }
        Err(Error::new(
            502,
            "region_detection_failed",
            "Cannot select CodeAgent service; check company network/VPN",
        ))
    }
    async fn auth_headers(&self, state: &mut State) -> Result<HeaderMap> {
        let session = self.access_locked(state).await?;
        self.region(state).await?;
        let s = |k: &str| session[k].as_str().unwrap_or("").to_string();
        let version = self.w3["client_version"].as_str().unwrap_or("1.2615.01");
        headers(vec![
            ("x-auth-token", s("access_token")),
            ("x-agent-user-account", s("account")),
            ("depart", s("department")),
            ("x-agent-user-department", s("department")),
            ("Agent-Type", "AgentCenter".into()),
            ("area", state.region.clone().unwrap_or_default()),
            ("plugin-version", format!("cli-{version}")),
            ("x-agent-client-version", version.into()),
            ("app-id", self.w3["client_id"].as_str().unwrap_or("").into()),
            ("x-error-propagation", "true".into()),
            ("X-Language", "en-us".into()),
        ])
    }
    async fn agent_detail(&self, state: &mut State, headers: HeaderMap) -> Result<Value> {
        let base = format!(
            "{}/v1/agent-center/agents",
            endpoint(&self.w3, "promptcenter_base")
        );
        let id = if let Some(id) = self.w3["agent_id"].as_str() {
            id.trim().to_owned()
        } else if let Some((id, expires)) = &state.agent
            && now() < *expires
        {
            id.clone()
        } else {
            let mut url = Url::parse(&format!("{base}/useragents"))
                .map_err(|_| Error::bad("Invalid PromptCenter URL"))?;
            url.query_pairs_mut()
                .append_pair("show_plugin", "true")
                .append_pair("is_primary_agent", "true")
                .append_pair("supported_client", "CodeAgentCLI");
            let list = self.json(url.as_str(), None, headers.clone()).await?;
            let id = catalog::agent_id(list)
                .map_err(|e| Error::new(502, "agent_discovery_error", e.message))?;
            state.agent = Some((id.clone(), now() + 300.));
            id
        };
        let mut url = Url::parse(&format!("{base}/detail"))
            .map_err(|_| Error::bad("Invalid PromptCenter URL"))?;
        url.query_pairs_mut()
            .append_pair("agent_id", &id)
            .append_pair("include_busy_idle_info", "true");
        self.json(url.as_str(), None, headers).await
    }
    pub async fn models(&self, refresh: bool) -> Result<Vec<Value>> {
        let mut state = self.state.lock().await;
        if !refresh && state.checked > now() - 300. {
            return Ok(state.rows.clone());
        }
        let mut h = self.auth_headers(&mut state).await?;
        let identity = json!({"account":state.session.as_ref().unwrap()["account"],
            "api_base":self.w3["api_base"],"region":state.region,
            "promptcenter_base":self.w3["promptcenter_base"],"agent_id":self.w3["agent_id"]});
        let path = self.path.with_file_name("catalog-cache.json");
        let mut result = self.agent_detail(&mut state, h.clone()).await;
        if result.as_ref().is_err_and(|e| e.status == 401)
            && self.recover_401(&mut state, &mut h).await?
        {
            result = self.agent_detail(&mut state, h).await;
        }
        let resolved = state.agent.as_ref().map(|(id, _)| id.as_str());
        let (rows, routes) = match result {
            Ok(payload) => {
                let (rows, routes) = catalog::parse_agent(payload)?;
                let cache = json!({"identity":identity,"saved_at":now(),"resolved_agent":resolved,
                    "models":rows,"routes":routes});
                if storage::save(&path, &cache).is_err() {
                    tracing::warn!("无法保存模型目录缓存");
                }
                (rows, routes)
            }
            Err(e)
                if e.code != "agent_discovery_error"
                    && [429, 500, 502, 503, 504].contains(&e.status) =>
            {
                let cache = storage::load(&path)
                    .ok()
                    .filter(|c| {
                        c["identity"] == identity
                            && resolved.is_none_or(|id| c["resolved_agent"] == id)
                            && now() - c["saved_at"].as_f64().unwrap_or(0.) >= 0.
                            && now() - c["saved_at"].as_f64().unwrap_or(0.) <= 86400.
                            && c["models"].is_array()
                            && c["routes"].is_object()
                    })
                    .ok_or(e)?;
                tracing::warn!("模型目录暂不可用，使用本地缓存");
                (
                    cache["models"].as_array().unwrap().clone(),
                    cache["routes"].clone(),
                )
            }
            Err(e) => return Err(e),
        };
        state.rows = rows.clone();
        state.routes = routes;
        state.checked = now();
        Ok(rows)
    }
    pub async fn login(&self, account: &str, password: &str) -> Result<()> {
        require(!account.trim().is_empty(), "Account is required")?;
        let account = account.trim();
        if password.is_empty() {
            return self.browser_login(account).await;
        }
        let token = self.password_login(account, password).await?;
        let session = self.token(
            json!({"access_token": token, "expires_in": 259200}),
            account,
        )?;
        self.verify_and_save(session, account).await
    }

    async fn browser_login(&self, account: &str) -> Result<()> {
        let code = uid("");
        let mut callback = Url::parse(&format!(
            "{}/oauth/callback",
            endpoint(&self.w3, "api_base")
        ))
        .unwrap();
        callback.query_pairs_mut().append_pair("client_code", &code);
        let mut auth = Url::parse(&format!(
            "{}/oauth2/authorize",
            endpoint(&self.w3, "auth_base")
        ))
        .unwrap();
        auth.query_pairs_mut().extend_pairs([
            ("client_id", self.w3["client_id"].as_str().unwrap_or("")),
            ("redirect_uri", callback.as_str()),
            ("scope", self.w3["scope"].as_str().unwrap_or("")),
            ("response_type", "code"),
            (
                "scope_resource",
                self.w3["scope_resource"].as_str().unwrap_or(""),
            ),
        ]);
        println!("请在浏览器完成 W3 登录和多因素认证，按 Ctrl+C 可取消。");
        if webbrowser::open(auth.as_str()).is_err() {
            println!("{auth}");
        }
        let deadline = tokio::time::Instant::now() + Duration::from_secs(300);
        while tokio::time::Instant::now() < deadline {
            let reply = self
                .json(
                    &format!("{}/oauth/getToken", endpoint(&self.w3, "api_base")),
                    Some(json!({"clientCode":code,"redirectUrl":callback.as_str()})),
                    headers(vec![("x-agent-user-account", account.into())])?,
                )
                .await;
            match reply {
                Ok(v) => {
                    let data = v.get("data").unwrap_or(&v);
                    if data["access_token"].as_str().is_some_and(|s| !s.is_empty()) {
                        let session = self.token(v, account)?;
                        return self.verify_and_save(session, account).await;
                    }
                }
                Err(e) if [401, 403, 404, 425, 429, 500, 502, 503, 504].contains(&e.status) => {}
                Err(e) => return Err(e),
            }
            tokio::time::sleep(Duration::from_secs(1)).await;
        }
        Err(Error::new(
            504,
            "login_timeout",
            "W3 browser login timed out",
        ))
    }
    async fn verify_and_save(&self, mut session: Value, account: &str) -> Result<()> {
        let detail = auth_business(
            Self::auth_json(
                &self.client,
                "verify",
                &format!(
                    "{}/auth/internal/getUserDetail",
                    endpoint(&self.w3, "api_base")
                ),
                Some(json!({})),
                headers(vec![
                    (
                        "x-auth-token",
                        session["access_token"].as_str().unwrap().into(),
                    ),
                    ("x-agent-user-account", account.into()),
                ])?,
            )
            .await?,
            "verify",
        )?;
        require(
            detail.get("departmentPath").is_some()
                || detail["userAccount"].is_string()
                || detail["account"].is_string(),
            "W3 user details could not be verified",
        )?;
        require(
            detail["userAccount"]
                .as_str()
                .or(detail["account"].as_str())
                .is_none_or(|s| s.eq_ignore_ascii_case(account)),
            "W3 user details belong to another account",
        )?;
        session["department"] = self.w3["department"]
            .as_str()
            .filter(|s| !s.is_empty())
            .or(detail["departmentPath"].as_str())
            .unwrap_or("")
            .into();
        let r = detail["region"].as_str().unwrap_or("").to_lowercase();
        let r = match r.as_str() {
            "y" => "yellow",
            "g" => "green",
            r => r,
        };
        if matches!(r, "yellow" | "green") {
            session["region"] = r.into();
        }
        let mut state = self.state.lock().await;
        storage::save(&self.path, &session)?;
        state.last_refresh = None;
        state.session = Some(session);
        state.region = None;
        state.agent = None;
        state.checked = 0.;
        state.rows.clear();
        state.routes = json!({});
        Ok(())
    }
    async fn auth_json(
        client: &Client,
        stage: &str,
        url: &str,
        body: Option<Value>,
        h: HeaderMap,
    ) -> Result<Value> {
        let mut request = client.post(url).headers(h);
        if let Some(body) = body {
            request = request.json(&body);
        }
        let response = request.send().await.map_err(|e| {
            let e = Error::from(e);
            Error::new(
                e.status,
                "w3_login_error",
                format!("W3 [{stage}] {}", e.message),
            )
        })?;
        read_auth_response(response, stage).await
    }
    async fn password_login(&self, account: &str, password: &str) -> Result<String> {
        let login_url = endpoint(&self.w3, "login_url");
        // Keep each sign-in isolated from previous attempts and inference.
        let client = Self::http_client(&self.config)?.build()?;
        let response = client.post(&login_url)
            .json(&json!({"loginAccount":account,"uid":account,"password":password,"encryptedPasswordSwitch":"off"}))
            .send().await?;
        let mut cookies: std::collections::BTreeMap<String, String> = response
            .cookies()
            .map(|c| (c.name().to_string(), c.value().to_string()))
            .collect();
        let response = read_auth_response(response, "password").await?;
        if let mfa::PasswordOutcome::MfaRequired = validate_password_response(&response, account)? {
            return Err(Error::new(
                401,
                "mfa_required",
                "此账号需要二次验证，当前版本不支持终端验证码。请重新登录，密码留空以使用浏览器。",
            ));
        }
        require(!cookies.is_empty(), "W3 [password] SSO returned no cookies")?;
        let mut pairs = Vec::new();
        for name in ["hwssot", "hwssot3", "hwsso_login", "login_sid"] {
            if let Some(value) = cookies.remove(name) {
                pairs.push(format!("{name}={value}"));
            }
        }
        pairs.extend(
            cookies
                .into_iter()
                .map(|(name, value)| format!("{name}={value}")),
        );
        let reply = Self::auth_json(
            &client,
            "cookie-token",
            &format!(
                "{}/opsService/cookie/getToken",
                endpoint(&self.w3, "api_base")
            ),
            Some(json!({})),
            headers(vec![("Cookie", pairs.join("; "))])?,
        )
        .await?;
        let token = auth_business(reply, "cookie-token")?;
        let token = token
            .as_str()
            .filter(|s| !s.trim().is_empty())
            .ok_or_else(|| {
                Error::upstream("W3 [cookie-token] Expected a non-empty token in data")
            })?;
        Ok(token.to_string())
    }
    pub async fn completion(
        &self,
        body: &mut Value,
        protocol: &str,
        session: Option<&str>,
    ) -> Result<reqwest::Response> {
        self.models(false).await?;
        let mut state = self.state.lock().await;
        let requested = body["model"]
            .as_str()
            .ok_or_else(|| Error::bad("model is required"))?
            .to_string();
        let entry = self.config["models"][&requested]
            .as_str()
            .unwrap_or(&requested)
            .to_string();
        require(
            state.rows.iter().any(|m| m["id"] == entry),
            format!("Unknown model {requested:?}; refresh /v1/models"),
        )
        .map_err(|e| Error::new(404, "model_not_found", e.message))?;
        let target = catalog::route_target(&entry, &state.routes[&entry]["route_models"])?;
        let mut defaults = json!({});
        let mut forced_thinking = None;
        for id in [&entry, &target] {
            let route = &state.routes[id];
            if let Some(params) = route["model_param"].as_object() {
                defaults.as_object_mut().unwrap().extend(params.clone());
            }
            if let Some(enabled) = route["enable_thinking"].as_bool() {
                forced_thinking = Some(enabled);
            }
            if route["reasoning_effort"].is_string() && defaults["reasoning_effort"].is_null() {
                defaults["reasoning_effort"] = route["reasoning_effort"].clone();
            }
        }
        if body["max_tokens"].is_null() && body["max_completion_tokens"].is_null() {
            let limit = self.config["max_output_tokens"].as_u64().or_else(|| {
                if protocol != "chat" {
                    state
                        .rows
                        .iter()
                        .filter(|r| r["id"] == entry || r["id"] == target)
                        .filter_map(|r| r["max_output_tokens"].as_u64())
                        .min()
                } else {
                    None
                }
            });
            if let Some(n) = limit {
                body["max_tokens"] = n.into();
            }
        }
        if protocol != "chat" && body.get("enable_thinking").is_none() {
            body["enable_thinking"] = false.into();
        }
        let thinking = [
            "enable_thinking",
            "thinking",
            "chat_template_kwargs",
            "reasoning",
        ];
        defaults
            .as_object_mut()
            .unwrap()
            .extend(body.as_object().unwrap().clone());
        *body = defaults;
        body["model"] = target.clone().into();
        if !thinking.iter().any(|k| body.get(k).is_some())
            && let Some(e) = body["reasoning_effort"].as_str()
        {
            body["enable_thinking"] = (!matches!(e, "" | "none" | "off" | "无")).into();
        }
        if let Some(enabled) = forced_thinking {
            body["enable_thinking"] = enabled.into();
        }
        if body["stream"] == true
            && body["tools"].as_array().is_some_and(|a| !a.is_empty())
            && body.get("tool_stream").is_none()
        {
            body["tool_stream"] = true.into();
        }
        let url = format!("{}/api/v2/chat/completions", self.region(&mut state).await?);
        let mut h = self.auth_headers(&mut state).await?;
        drop(state);
        let title = body["messages"].as_array().is_some_and(|a| {
            a.iter().any(|m| {
                matches!(m["role"].as_str(), Some("system" | "developer"))
                    && m["content"]
                        .to_string()
                        .contains("Generate a concise, sentence-case title (3-7 words)")
            })
        });
        h.insert(
            "x-codeagent-request-kind",
            if title {
                "title_generation"
            } else {
                "main_conversation"
            }
            .parse()
            .unwrap(),
        );
        h.insert(
            "x-snap-traceid",
            uuid::Uuid::new_v4().to_string().parse().unwrap(),
        );
        if let Some(s) = session.and_then(|s| uuid::Uuid::parse_str(s).ok()) {
            h.insert("x-session-id", s.to_string().parse().unwrap());
        }
        let bytes = wire_body(body)?;
        let mut recovered = false;
        for attempt in 0..3 {
            h.insert("x-snap-span-id", uid("")[..16].parse().unwrap());
            let response = self
                .client
                .post(&url)
                .headers(h.clone())
                .header("Content-Type", "application/json")
                .body(bytes.clone())
                .send()
                .await?;
            let status = response.status().as_u16();
            if response.status().is_success() {
                return Ok(response);
            }
            let switch = response
                .headers()
                .get("need-switch-model")
                .and_then(|v| v.to_str().ok())
                .is_some_and(|s| matches!(s, "true" | "1"));
            if status == 401 && attempt < 2 && !switch && !recovered {
                let mut state = self.state.lock().await;
                if self.recover_401(&mut state, &mut h).await? {
                    recovered = true;
                    continue;
                }
            }
            let retry_after = response
                .headers()
                .get("retry-after")
                .and_then(|v| v.to_str().ok())
                .filter(|s| !s.is_empty() && s.len() <= 6 && s.bytes().all(|c| c.is_ascii_digit()))
                .map(str::to_string);
            let delay = response
                .headers()
                .get("retry-after")
                .and_then(|v| v.to_str().ok())
                .and_then(|s| {
                    s.parse::<u64>().ok().or_else(|| {
                        httpdate::parse_http_date(s).ok().map(|t| {
                            t.duration_since(std::time::SystemTime::now())
                                .unwrap_or_default()
                                .as_secs()
                        })
                    })
                })
                .unwrap_or(1 << attempt);
            let mut raw = vec![];
            let mut response = response;
            while raw.len() < 65536 {
                match response.chunk().await {
                    Ok(Some(b)) => raw.extend_from_slice(&b[..b.len().min(65536 - raw.len())]),
                    _ => break,
                }
            }
            if attempt < 2 && !switch && [429, 500, 502, 503, 504].contains(&status) && delay <= 30
            {
                tracing::warn!(status, delay, "上游错误，稍后重试");
                tokio::time::sleep(Duration::from_secs(delay)).await;
                continue;
            }
            let text: String = String::from_utf8_lossy(&raw)
                .chars()
                .flat_map(|c| {
                    if c.is_control() {
                        c.escape_default().to_string().chars().collect::<Vec<_>>()
                    } else {
                        vec![c]
                    }
                })
                .collect();
            let mut error = Error::new(
                status,
                if switch {
                    "model_unavailable"
                } else {
                    "upstream_error"
                },
                format!("Upstream HTTP {status}: {text}"),
            );
            error.retry_after = retry_after;
            if status == 413 {
                error.message += &format!("; request_size={}", request_sizes(body, bytes.len()));
            }
            return Err(error);
        }
        unreachable!()
    }
}
pub async fn bounded(mut r: reqwest::Response, limit: usize) -> Result<Vec<u8>> {
    let mut out = vec![];
    while let Some(b) = r.chunk().await? {
        if out.len() + b.len() > limit {
            return Err(Error::upstream("Upstream response too large"));
        }
        out.extend_from_slice(&b);
    }
    Ok(out)
}
pub fn wire_body(body: &mut Value) -> Result<Vec<u8>> {
    let mut bytes = serde_json::to_vec(body)?;
    if bytes.len() > 4 * 1024 * 1024 {
        let before = bytes.len();
        let mut remaining = before;
        let replacement = json!({"type":"text","text":""});
        let replacement_bytes = serde_json::to_vec(&replacement)?.len();
        let mut count = 0;
        if let Some(messages) = body["messages"].as_array_mut() {
            'messages: for m in messages {
                if let Some(parts) = m["content"].as_array_mut() {
                    for p in parts {
                        if remaining <= 4 * 1024 * 1024 {
                            break 'messages;
                        }
                        if matches!(
                            p["type"].as_str(),
                            Some("image" | "image_url" | "input_image")
                        ) {
                            // Compact JSON sizes are additive: account for only the
                            // replaced block, avoiding a full serialization per image.
                            remaining =
                                remaining - serde_json::to_vec(p)?.len() + replacement_bytes;
                            *p = replacement.clone();
                            count += 1;
                        }
                    }
                }
            }
        }
        if count > 0 {
            bytes = serde_json::to_vec(body)?;
            tracing::warn!(
                images = count,
                before,
                after = bytes.len(),
                "上游请求超过 4 MiB，已从最旧图片开始按需清空内容"
            );
        }
    }
    Ok(bytes)
}

pub fn request_sizes(body: &Value, wire_bytes: usize) -> Value {
    fn size(v: &Value) -> usize {
        serde_json::to_vec(v).map_or(0, |v| v.len())
    }
    fn images(v: &Value) -> (usize, usize) {
        match v {
            Value::Object(o) => {
                if matches!(
                    v["type"].as_str(),
                    Some("image" | "input_image" | "image_url")
                ) {
                    (1, size(v))
                } else {
                    o.values()
                        .map(images)
                        .fold((0, 0), |(a, b), (c, d)| (a + c, b + d))
                }
            }
            Value::Array(a) => a
                .iter()
                .map(images)
                .fold((0, 0), |(a, b), (c, d)| (a + c, b + d)),
            _ => (0, 0),
        }
    }
    let (count, bytes) = images(&body["messages"]);
    json!({"total_bytes":wire_bytes,"messages_bytes_including_images":size(&body["messages"]),"image_blocks_bytes_within_messages":bytes,"image_count":count,"tool_definitions_bytes":(["tools","functions"].iter().filter_map(|k|body.get(k)).map(size).sum::<usize>()),"message_count":body["messages"].as_array().map(Vec::len)})
}

#[cfg(test)]
mod authorization_tests {
    use super::*;
    use axum::{Json, Router, http::StatusCode, response::AppendHeaders, routing::post};

    pub(super) async fn mock(app: Router) -> (Backend, tokio::task::JoinHandle<()>) {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move {
            axum::serve(listener, app).await.unwrap();
        });
        let mut backend = Backend::new(json!({}), Path::new(".")).unwrap();
        // Only the local fixture uses HTTP; production endpoints require HTTPS.
        backend.w3["login_url"] = format!("{base}/login").into();
        backend.w3["auth_base"] = base.clone().into();
        backend.w3["api_base"] = base.into();
        (backend, server)
    }

    #[test]
    fn password_rejects_incomplete_or_conflicting_status() {
        for bad in [
            json!({}),
            json!({"success":true,"data":{"csKey":" "}}),
            json!({"success":false,"accountInfo":{"bifactor":true}}),
            json!({"code":200,"data":{"errCode":"denied","csKey":"fixture"}}),
            json!({"accountInfo":{"bifactor":"unknown"},"csKey":"fixture"}),
            json!({"accountInfo":{"bifactor":true},"data":{"csKey":"fixture"}}),
            json!({"accountInfo":{"bifactor":true}}),
            json!({"accountInfo":{"bifactor":true,"mfaKey":"  "}}),
            json!({"accountInfo":{"bifactor":true,"mfaKey":"fixture","csKey":"fixture"}}),
            json!({"accountInfo":{"userAccount":"other"},"data":{"csKey":"fixture"}}),
        ] {
            assert!(validate_password_response(&bad, "user").is_err());
        }
    }

    #[test]
    fn password_response_distinguishes_mfa_from_success() {
        let pending = json!({"accountInfo":{"bifactor":true,"mfaKey":"fixture"}});
        assert!(matches!(
            validate_password_response(&pending, "user"),
            Ok(mfa::PasswordOutcome::MfaRequired)
        ));
        let complete = json!({"data":{"csKey":"fixture"}});
        assert!(matches!(
            validate_password_response(&complete, "user"),
            Ok(mfa::PasswordOutcome::Success)
        ));
    }

    #[tokio::test]
    async fn failed_password_attempt_preserves_previous_session() {
        let app = Router::new().route(
            "/login",
            post(|| async {
                (
                    [("set-cookie", "login_sid=fixture; Path=/")],
                    Json(json!({"statusCode":200,"errorCode":401,"message":"fixture-secret"})),
                )
            }),
        );
        let (mut backend, server) = mock(app).await;
        let dir = std::env::temp_dir().join(uid("gateway-login-failure-"));
        backend.path = dir.join("session.json");
        let previous = json!({"account":"previous","access_token":"previous-token"});
        storage::save(&backend.path, &previous).unwrap();
        backend.state.get_mut().session = Some(previous.clone());
        let error = backend.login("user", "fixture-password").await.unwrap_err();
        assert_eq!(error.status, 401);
        assert!(!error.message.contains("fixture-secret"));
        assert_eq!(storage::load(&backend.path).unwrap(), previous);
        assert_eq!(backend.state.get_mut().session.as_ref(), Some(&previous));
        std::fs::remove_dir_all(dir).unwrap();
        server.abort();
    }

    #[tokio::test]
    async fn authentication_errors_never_echo_upstream_payloads() {
        let app = Router::new()
            .route(
                "/login",
                post(|| async { "unexpected HTML fixture-secret" }),
            )
            .route(
                "/failure",
                post(|| async { (StatusCode::UNAUTHORIZED, "fixture-secret") }),
            );
        let (backend, server) = mock(app).await;
        for path in ["login", "failure"] {
            let url = format!("{}/{path}", endpoint(&backend.w3, "api_base"));
            let response = backend.client.post(url).send().await.unwrap();
            let error = read_auth_response(response, "password").await.unwrap_err();
            assert!(error.message.contains("[password]"));
            assert!(!error.message.contains("fixture-secret"));
        }
        let error = auth_business(
            json!({"success":false,"message":"fixture-secret"}),
            "verify",
        )
        .unwrap_err();
        assert!(!error.message.contains("fixture-secret"));
        server.abort();
    }

    #[tokio::test]
    async fn password_cookie_exchange_verifies_and_saves_session() {
        let app = Router::new()
            .route("/login", post(|Json(body): Json<Value>| async move {
                assert_eq!(body["password"], "fixture-password");
                (AppendHeaders([("set-cookie", "login_sid=sid; Path=/"),
                  ("set-cookie", "hwsso_login=login; Path=/"),
                  ("set-cookie", "hwssot3=t3; Path=/sso"),
                  ("set-cookie", "hwssot=t; Path=/"),
                  ("set-cookie", "other_sso=extra; Path=/sso")]),
                 Json(json!({"accountInfo":{"userAccount":"user","csKey":"fixture"}})))
            }))
            .route("/opsService/cookie/getToken", post(|h: HeaderMap, Json(body): Json<Value>| async move {
                assert_eq!(h.get_all("cookie").iter().count(), 1);
                assert_eq!(h["cookie"], "hwssot=t; hwssot3=t3; hwsso_login=login; login_sid=sid; other_sso=extra");
                assert_eq!(body, json!({}));
                Json(json!({"code":200,"data":"fixture-token"}))
            }))
            .route("/auth/internal/getUserDetail", post(|h: HeaderMap| async move {
                assert!(!h.contains_key("cookie"));
                assert_eq!(h["x-auth-token"], "fixture-token");
                assert_eq!(h["x-agent-user-account"], "user");
                Json(json!({"code":200,"data":{"userAccount":"user","departmentPath":"fixture-dept","region":"G"}}))
            }));
        let (mut backend, server) = mock(app).await;
        let dir = std::env::temp_dir().join(uid("gateway-login-"));
        std::fs::create_dir(&dir).unwrap();
        backend.path = dir.join("session.json");
        let started = now();
        backend.login("user", "fixture-password").await.unwrap();
        let session = storage::load(&backend.path).unwrap();
        assert_eq!(session["access_token"], "fixture-token");
        assert_eq!(session["refresh_token"], "");
        assert_eq!(session["department"], "fixture-dept");
        assert_eq!(session["region"], "green");
        let expires = session["expires"].as_f64().unwrap();
        assert!(expires >= started + 259200. && expires <= now() + 259200.);
        std::fs::remove_dir_all(dir).unwrap();
        server.abort();
    }

    #[tokio::test]
    async fn password_timeout_does_not_start_browser_authorization() {
        let app = Router::new().route(
            "/login",
            post(|| async { std::future::pending::<StatusCode>().await }),
        );
        let (mut backend, server) = mock(app).await;
        backend.config["timeout"] = json!(0.2);
        let error = tokio::time::timeout(
            Duration::from_secs(5),
            backend.login("user", "fixture-password"),
        )
        .await
        .unwrap()
        .unwrap_err();
        assert_eq!(error.code, "upstream_connection_error");
        assert!(error.message.contains("timeout"));
        server.abort();
    }

    #[tokio::test]
    async fn password_mfa_stops_before_exchange_and_preserves_session() {
        let app = Router::new().route(
            "/login",
            post(|h: HeaderMap, Json(body): Json<Value>| async move {
                assert!(!h.contains_key("cookie"));
                assert_eq!(body["loginAccount"], "mfa");
                (
                    [("set-cookie", "hwssot=stale; Path=/")],
                    Json(json!({"accountInfo":{"bifactor":true,"mfaKey":"fixture-mfa"}})),
                )
            }),
        );
        let (mut backend, server) = mock(app).await;
        let dir = std::env::temp_dir().join(uid("gateway-mfa-"));
        backend.path = dir.join("session.json");
        let previous = json!({"account":"previous","access_token":"previous-token"});
        storage::save(&backend.path, &previous).unwrap();
        backend.state.get_mut().session = Some(previous.clone());
        let error = tokio::time::timeout(
            Duration::from_secs(5),
            backend.login("mfa", "fixture-password"),
        )
        .await
        .unwrap()
        .unwrap_err();
        assert_eq!(error.code, "mfa_required");
        assert!(!error.message.contains("fixture-mfa"));
        assert!(!error.message.contains("fixture-password"));
        assert_eq!(storage::load(&backend.path).unwrap(), previous);
        assert_eq!(backend.state.get_mut().session.as_ref(), Some(&previous));
        std::fs::remove_dir_all(dir).unwrap();
        server.abort();
    }

    #[tokio::test]
    async fn password_exchange_errors_hide_response() {
        let app = Router::new()
            .route(
                "/login",
                post(|| async {
                    (
                        [("set-cookie", "hwssot=fixture; Path=/")],
                        Json(json!({"data":{"csKey":"fixture"}})),
                    )
                }),
            )
            .route(
                "/opsService/cookie/getToken",
                post(|| async {
                    (
                        StatusCode::BAD_REQUEST,
                        Json(json!({"message":"SSO cookie rejected"})),
                    )
                }),
            );
        let (backend, server) = mock(app).await;
        let error = backend.login("user", "fixture-password").await.unwrap_err();
        assert_eq!(error.status, 400);
        assert!(error.message.contains("W3 [cookie-token] HTTP 400"));
        assert!(!error.message.contains("SSO cookie rejected"));
        assert!(!error.message.contains("fixture-password"));
        server.abort();
    }
}

#[cfg(test)]
mod session_tests;
