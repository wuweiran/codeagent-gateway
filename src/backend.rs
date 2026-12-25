use crate::{
    catalog,
    error::{Error, Result, now, object, require, uid},
    storage,
};
use reqwest::{
    Client, Url,
    cookie::{CookieStore, Jar},
    header::HeaderMap,
};
use serde_json::{Value, json};
use std::sync::Arc;
use std::{
    path::{Path, PathBuf},
    time::Duration,
};
use tokio::sync::Mutex;

const YELLOW: &str = "https://snapengine.cida.cce.prod-szv-y.dragon.tools.huawei.com";
const GREEN: &str = "https://snapengine.cida.cce.prod-szv-g.dragon.tools.huawei.com";
struct State {
    session: Option<Value>,
    region: Option<String>,
    rows: Vec<Value>,
    routes: Value,
    checked: f64,
}
pub struct Backend {
    pub config: Value,
    pub client: Client,
    jar: Arc<Jar>,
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
        for key in ["api_base", "auth_base", "login_url", "inference_base"] {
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
        let timeout = config["timeout"].as_f64().unwrap_or(120.);
        require(
            timeout > 0. && timeout <= 1800.,
            "timeout must be 1..1800 seconds",
        )?;
        let jar = Arc::new(Jar::default());
        let mut b = Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .cookie_provider(jar.clone())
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
        Ok(Self {
            config,
            client: b.build()?,
            jar,
            w3,
            path: dir.join("session.json"),
            state: Mutex::new(State {
                session: None,
                region: None,
                rows: vec![],
                routes: json!({}),
                checked: 0.,
            }),
        })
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
    async fn access_locked(&self, state: &mut State) -> Result<Value> {
        let mut session = match &state.session {
            Some(s) => s.clone(),
            None => storage::load(&self.path)?,
        };
        if session["expires"].as_f64().unwrap_or(0.) <= now() + 300. {
            let refresh = session["refresh_token"]
                .as_str()
                .filter(|s| !s.is_empty())
                .ok_or_else(|| {
                    Error::new(401, "login_required", "Session expired; run login again")
                })?;
            let account = session["account"]
                .as_str()
                .ok_or_else(|| Error::bad("Invalid saved account"))?;
            let payload = self
                .json(
                    &format!("{}/oauth/refreshToken", endpoint(&self.w3, "api_base")),
                    Some(json!({})),
                    headers(vec![
                        ("x-refresh-token", refresh.into()),
                        ("x-agent-user-account", account.into()),
                    ])?,
                )
                .await?;
            let mut updated = self.token(payload, account)?;
            if updated["refresh_token"] == "" {
                updated["refresh_token"] = refresh.into();
            }
            for k in ["department", "region"] {
                if let Some(v) = session.get(k) {
                    updated[k] = v.clone();
                }
            }
            storage::save(&self.path, &updated)?;
            session = updated;
        }
        state.session = Some(session.clone());
        Ok(session)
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
    pub async fn models(&self, refresh: bool) -> Result<Vec<Value>> {
        let mut state = self.state.lock().await;
        if !refresh && state.checked > now() - 300. {
            return Ok(state.rows.clone());
        }
        let h = self.auth_headers(&mut state).await?;
        let identity = json!({"account":state.session.as_ref().unwrap()["account"],"api_base":self.w3["api_base"],"region":state.region});
        let path = self.path.with_file_name("catalog-cache.json");
        let result = self
            .json(
                &format!(
                    "{}/chat/modles?checkUserPermission=TRUE",
                    endpoint(&self.w3, "api_base")
                ),
                None,
                h,
            )
            .await
            .and_then(catalog::parse);
        let (rows, routes) = match result {
            Ok((rows, routes)) => {
                if storage::save(&path,&json!({"identity":identity,"saved_at":now(),"result":{"data":rows},"routes":routes})).is_err(){tracing::warn!("无法保存模型目录缓存");}
                (rows, routes)
            }
            Err(e) if [429, 500, 502, 503, 504].contains(&e.status) => {
                let cache = storage::load(&path)
                    .ok()
                    .filter(|c| {
                        c["identity"] == identity
                            && now() - c["saved_at"].as_f64().unwrap_or(0.) >= 0.
                            && now() - c["saved_at"].as_f64().unwrap_or(0.) <= 86400.
                            && c["result"]["data"].is_array()
                            && c["routes"].is_object()
                    })
                    .ok_or(e)?;
                tracing::warn!("模型目录暂不可用，使用本地缓存");
                (
                    cache["result"]["data"].as_array().unwrap().clone(),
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
        let authorized = if password.is_empty() {
            false
        } else {
            self.password_login(account, password, &auth).await?
        };
        if !authorized {
            println!("请在浏览器完成 W3 登录和多因素认证，按 Ctrl+C 可取消。");
            if webbrowser::open(auth.as_str()).is_err() {
                println!("{auth}");
            }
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
                        let mut session = self.token(v, account)?;
                        let detail = catalog::business(
                            self.json(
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
                        storage::save(&self.path, &session)?;
                        let mut state = self.state.lock().await;
                        state.session = Some(session);
                        state.region = None;
                        return Ok(());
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
    async fn password_login(&self, account: &str, password: &str, auth: &Url) -> Result<bool> {
        let response=self.json(&endpoint(&self.w3,"login_url"),Some(json!({"loginAccount":account,"uid":account,"password":password,"encryptedPasswordSwitch":"off"})),HeaderMap::new()).await?;
        if response["accountInfo"]["bifactor"] == true
            || response["accountInfo"]["bifactor"] == "true"
        {
            return Ok(false);
        }
        let response = catalog::business(response)?;
        require(
            response["accountInfo"]["userAccount"]
                .as_str()
                .is_none_or(|s| s.eq_ignore_ascii_case(account)),
            "SSO returned different account",
        )?;
        let login_url = Url::parse(&endpoint(&self.w3, "login_url")).unwrap();
        if !self
            .jar
            .cookies(&login_url)
            .and_then(|h| h.to_str().ok().map(str::to_string))
            .is_some_and(|s| {
                s.split("; ")
                    .any(|p| p.starts_with("hwssot=") || p.starts_with("hwsso_login="))
            })
        {
            return Ok(false);
        }
        let page = self.authorize(auth.clone(), None, None).await?;
        let form = {
            let doc = scraper::Html::parse_document(&page.1);
            let fs = scraper::Selector::parse("form").unwrap();
            let ins = scraper::Selector::parse("input[type=hidden][name]").unwrap();
            doc.select(&fs).next().map(|f| {
                (
                    f.value().attr("action").unwrap_or("").to_string(),
                    f.select(&ins)
                        .map(|e| {
                            (
                                e.value().attr("name").unwrap().to_string(),
                                e.value().attr("value").unwrap_or("").to_string(),
                            )
                        })
                        .collect::<Vec<_>>(),
                )
            })
        };
        if let Some((action, mut fields)) = form {
            let target = page
                .0
                .join(&action)
                .map_err(|_| Error::bad("Invalid consent action"))?;
            require(
                target.origin() == auth.origin(),
                "Consent points outside authorization service",
            )?;
            fields.retain(|(k, _)| k != "authorize");
            fields.push(("authorize".into(), "1".into()));
            self.authorize(target, Some(fields), Some(auth)).await?;
        }
        Ok(true)
    }
    async fn authorize(
        &self,
        mut url: Url,
        mut fields: Option<Vec<(String, String)>>,
        referer: Option<&Url>,
    ) -> Result<(Url, String)> {
        let stage = if fields.is_some() {
            "consent"
        } else {
            "authorize"
        };
        let allowed: Vec<_> = ["api_base", "auth_base", "login_url"]
            .iter()
            .filter_map(|k| Url::parse(&endpoint(&self.w3, k)).ok().map(|u| u.origin()))
            .collect();
        for hop in 0..10 {
            require(
                allowed.contains(&url.origin()),
                "Authorization redirected outside configured service",
            )?;
            let mut req = if let Some(ref f) = fields {
                let mut req = self.client.post(url.clone()).form(f);
                if let Some(source) = referer.filter(|source| source.origin() == url.origin()) {
                    req = req
                        .header("Origin", source.origin().ascii_serialization())
                        .header("Referer", source.as_str());
                }
                req
            } else {
                self.client.get(url.clone())
            };
            let login = Url::parse(&endpoint(&self.w3, "login_url")).unwrap();
            let mut cookies = std::collections::BTreeMap::new();
            for (source, only_sso) in [(&url, false), (&login, true)] {
                if let Some(header) = self.jar.cookies(source)
                    && let Ok(value) = header.to_str()
                {
                    for pair in value.split("; ") {
                        if let Some((name, value)) = pair.split_once('=')
                            && (!only_sso || matches!(name, "hwssot" | "hwsso_login"))
                        {
                            cookies.insert(name.to_string(), value.to_string());
                        }
                    }
                }
            }
            if !cookies.is_empty() {
                req = req.header(
                    "Cookie",
                    cookies
                        .into_iter()
                        .map(|(k, v)| format!("{k}={v}"))
                        .collect::<Vec<_>>()
                        .join("; "),
                );
            }
            let resp = req.send().await?;
            if resp.status().is_redirection() {
                let location = resp
                    .headers()
                    .get("location")
                    .and_then(|h| h.to_str().ok())
                    .ok_or_else(|| Error::bad("Invalid authorization redirect"))?;
                url = url
                    .join(location)
                    .map_err(|_| Error::bad("Invalid redirect"))?;
                if !matches!(resp.status().as_u16(), 307 | 308) {
                    fields = None;
                }
                continue;
            }
            if !resp.status().is_success() {
                return Err(Error::new(
                    resp.status().as_u16(),
                    "w3_authorize_error",
                    format!(
                        "W3 [{stage}] HTTP {}; method={}; endpoint={}{}; redirects={hop}",
                        resp.status().as_u16(),
                        if fields.is_some() { "POST" } else { "GET" },
                        url.origin().ascii_serialization(),
                        url.path()
                    ),
                ));
            }
            let bytes = bounded(resp, 2 * 1024 * 1024).await?;
            return Ok((url, String::from_utf8_lossy(&bytes).into_owned()));
        }
        Err(Error::bad("Too many authorization redirects"))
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
            self.config["models"].get(&requested).is_some()
                || state.rows.iter().any(|m| m["id"] == entry),
            format!("Unknown model {requested:?}; refresh /v1/models"),
        )
        .map_err(|e| Error::new(404, "model_not_found", e.message))?;
        let row = &state.routes[&entry];
        let custom = object(&row["customConfig"]);
        let route_value = row.get("route_models").or(custom.get("route_models"));
        let entries: Value = route_value
            .map(|v| {
                if let Some(s) = v.as_str() {
                    serde_json::from_str(s).unwrap_or(Value::Null)
                } else {
                    v.clone()
                }
            })
            .unwrap_or(json!([]));
        let target = if row["isAutoRoute"] == true && row["autoRouteTo"].as_str().is_some() {
            row["autoRouteTo"].as_str().unwrap().to_string()
        } else if let Some(routes) = entries.as_array().filter(|a| !a.is_empty()) {
            let candidates: Vec<_> = routes
                .iter()
                .filter_map(|r| {
                    let level = r["model_level"]
                        .as_str()
                        .or(r["modelLevel"].as_str())
                        .unwrap_or("");
                    let id = r["model_id"].as_str().or(r["modelId"].as_str())?;
                    if level == "classifier" || id.is_empty() {
                        None
                    } else {
                        Some((level, id))
                    }
                })
                .collect();
            ["large", "medium", "small"]
                .iter()
                .find_map(|l| {
                    candidates
                        .iter()
                        .find(|(level, _)| level == l)
                        .map(|(_, id)| *id)
                })
                .or(candidates.first().map(|(_, id)| *id))
                .ok_or_else(|| Error::upstream("Auto model has no target"))?
                .to_string()
        } else {
            require(
                entries.is_array() && row["isAutoRoute"] != true,
                "Invalid Auto model routing",
            )?;
            entry.clone()
        };
        let mut defaults = json!({});
        let mut forced = false;
        for id in [&entry, &target] {
            let row = &state.routes[id];
            defaults
                .as_object_mut()
                .unwrap()
                .extend(object(&row["modelParam"]).as_object().unwrap().clone());
            let custom = object(&row["customConfig"]);
            if custom["enable_thinking"].is_boolean() {
                defaults["enable_thinking"] = custom["enable_thinking"].clone();
            }
            forced |= custom["enable_thinking"] == true;
            if custom["reasoning_effort"].is_string() && defaults["reasoning_effort"].is_null() {
                defaults["reasoning_effort"] = custom["reasoning_effort"].clone();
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
        for key in [
            "model",
            "messages",
            "stream",
            "stream_options",
            "tools",
            "tool_choice",
            "parallel_tool_calls",
            "functions",
            "function_call",
            "store",
            "user",
            "metadata",
            "n",
        ] {
            defaults.as_object_mut().unwrap().remove(key);
        }
        let thinking = [
            "enable_thinking",
            "thinking",
            "chat_template_kwargs",
            "reasoning",
        ];
        if thinking.iter().any(|k| body.get(k).is_some()) {
            for k in thinking {
                defaults.as_object_mut().unwrap().remove(k);
            }
        }
        if !body["max_tokens"].is_null() || !body["max_completion_tokens"].is_null() {
            defaults.as_object_mut().unwrap().remove("max_tokens");
            defaults
                .as_object_mut()
                .unwrap()
                .remove("max_completion_tokens");
        }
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
        if forced {
            body["enable_thinking"] = true.into();
        }
        if body["stream"] == true
            && body["tools"].as_array().is_some_and(|a| !a.is_empty())
            && body.get("tool_stream").is_none()
        {
            body["tool_stream"] = true.into();
        }
        let base = state.routes[&target]["apiBaseUrl"]
            .as_str()
            .or(state.routes[&entry]["apiBaseUrl"].as_str())
            .map(str::to_owned);
        let url = if let Some(base) = base {
            let u = Url::parse(&base).map_err(|_| Error::bad("Invalid apiBaseUrl"))?;
            let trusted = [
                YELLOW.to_string(),
                GREEN.to_string(),
                endpoint(&self.w3, "api_base"),
                endpoint(&self.w3, "inference_base"),
            ];
            require(
                u.scheme() == "https"
                    && u.port_or_known_default() == Some(443)
                    && u.username().is_empty()
                    && u.password().is_none()
                    && u.query().is_none()
                    && u.fragment().is_none()
                    && trusted
                        .iter()
                        .any(|h| Url::parse(h).is_ok_and(|h| h.host_str() == u.host_str())),
                "Catalog apiBaseUrl is not trusted",
            )?;
            if base.trim_end_matches('/').ends_with("/chat/completions") {
                base
            } else {
                format!("{}/chat/completions", base.trim_end_matches('/'))
            }
        } else {
            format!("{}/api/v2/chat/completions", self.region(&mut state).await?)
        };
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
    use axum::{
        Json, Router,
        http::StatusCode,
        response::{Html, Redirect},
        routing::{get, post},
    };

    async fn mock(app: Router) -> (Backend, Url, tokio::task::JoinHandle<()>) {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move {
            axum::serve(listener, app).await.unwrap();
        });
        let mut backend = Backend::new(json!({}), Path::new(".")).unwrap();
        // Only the local fixture uses HTTP; production endpoints require HTTPS.
        backend.w3 =
            json!({"login_url":format!("{base}/login"), "auth_base":base, "api_base":base});
        (backend, Url::parse(&base).unwrap(), server)
    }

    #[tokio::test]
    async fn password_consent_sends_headers_cookies_and_hidden_fields() {
        let app = Router::new()
            .route("/login", post(|Json(body): Json<Value>| async move {
                assert_eq!(body["password"], "fixture-password");
                ([("set-cookie", "hwssot=fixture-sso; Path=/; HttpOnly")],
                    Json(json!({"accountInfo":{"userAccount":"user"}})))
            }))
            .route("/oauth2/authorize", get(|h: HeaderMap| async move {
                assert!(h["cookie"].to_str().unwrap().contains("hwssot=fixture-sso"));
                Html("<form action='/consent'><input type='hidden' name='csrf' value='fixture-csrf'></form>")
            }))
            .route("/consent", post(|h: HeaderMap, body: String| async move {
                let origin = format!("http://{}", h["host"].to_str().unwrap());
                assert_eq!(h["origin"].to_str().unwrap(), origin);
                assert_eq!(h["referer"].to_str().unwrap(), format!("{origin}/oauth2/authorize?client_code=fixture"));
                assert!(h["cookie"].to_str().unwrap().contains("hwssot=fixture-sso"));
                assert_eq!(body, "csrf=fixture-csrf&authorize=1");
                Redirect::to("/callback")
            }))
            .route("/callback", get(|h: HeaderMap| async move {
                assert!(!h.contains_key("origin"));
                assert!(!h.contains_key("referer"));
                "authorized"
            }));
        let (backend, base, server) = mock(app).await;
        let auth = base.join("/oauth2/authorize?client_code=fixture").unwrap();
        assert!(
            backend
                .password_login("user", "fixture-password", &auth)
                .await
                .unwrap()
        );
        server.abort();
    }

    #[tokio::test]
    async fn authorization_errors_identify_stage_and_redirect_without_query() {
        let app = Router::new()
            .route(
                "/start",
                get(|| async { Redirect::to("/failed?code=secret") }),
            )
            .route(
                "/failed",
                get(|| async { StatusCode::BAD_REQUEST }).post(|| async { StatusCode::FORBIDDEN }),
            );
        let (backend, base, server) = mock(app).await;
        let error = backend
            .authorize(base.join("/start").unwrap(), None, None)
            .await
            .unwrap_err();
        assert_eq!(error.status, 400);
        assert!(
            error
                .message
                .contains("W3 [authorize] HTTP 400; method=GET;")
        );
        assert!(error.message.ends_with("/failed; redirects=1"));
        assert!(!error.message.contains("secret"));
        let error = backend
            .authorize(base.join("/failed").unwrap(), Some(vec![]), Some(&base))
            .await
            .unwrap_err();
        assert_eq!(error.status, 403);
        assert!(
            error
                .message
                .contains("W3 [consent] HTTP 403; method=POST;")
        );
        server.abort();
    }
}
