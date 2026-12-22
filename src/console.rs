//! Terminal presentation matching the original CLI, including redirected output.
use crate::error::Error;
use serde_json::Value;
use std::{
    fmt,
    io::{self, IsTerminal, Write},
    sync::atomic::{AtomicBool, Ordering},
};
use tracing::{
    Event, Subscriber,
    field::{Field, Visit},
};
use tracing_subscriber::{
    fmt::{FmtContext, FormatEvent, FormatFields, format::Writer},
    registry::LookupSpan,
};

fn color(stderr: bool) -> bool {
    let eligible = std::env::var_os("NO_COLOR").is_none()
        && !std::env::var("TERM").is_ok_and(|v| v == "dumb")
        && if stderr {
            io::stderr().is_terminal()
        } else {
            io::stdout().is_terminal()
        };
    eligible && enable_ansi(stderr)
}
fn enable_ansi(_stderr: bool) -> bool {
    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::System::Console::{
            ENABLE_VIRTUAL_TERMINAL_PROCESSING, GetConsoleMode, GetStdHandle, STD_ERROR_HANDLE,
            STD_OUTPUT_HANDLE, SetConsoleMode,
        };
        let handle = GetStdHandle(if _stderr {
            STD_ERROR_HANDLE
        } else {
            STD_OUTPUT_HANDLE
        });
        let mut mode = 0;
        GetConsoleMode(handle, &mut mode) != 0
            && SetConsoleMode(handle, mode | ENABLE_VIRTUAL_TERMINAL_PROCESSING) != 0
    }
    #[cfg(not(windows))]
    true
}
fn styled(s: &str, code: &str, enabled: bool) -> String {
    if enabled {
        format!("\x1b[{code}m{s}\x1b[0m")
    } else {
        s.into()
    }
}
pub fn status(label: &str, message: &str, code: &str) {
    println!("{}  {message}", styled(label, code, color(false)));
    let _ = io::stdout().flush();
}
pub const PASSWORD_PROMPT: &str = "W3 密码（直接回车使用浏览器登录）：";
pub fn password() -> io::Result<String> {
    // std::io uses WriteConsoleW on Windows terminals. rpassword's default
    // prompt writes raw UTF-8 to CONOUT$, which depends on the active code page.
    eprint!("{PASSWORD_PROMPT}");
    io::stderr().flush()?;
    rpassword::read_password()
}
fn grouped(n: u64) -> String {
    let s = n.to_string();
    let mut out = String::new();
    for (i, c) in s.chars().enumerate() {
        if i > 0 && (s.len() - i).is_multiple_of(3) {
            out.push(',');
        }
        out.push(c);
    }
    out
}
pub fn model_listing(models: &[Value], ansi: bool) -> String {
    let mut out = format!(
        "\n{}\n",
        styled(
            &format!("可用模型（{} 个，以下为真实 ID）", models.len()),
            "1",
            ansi
        )
    );
    for m in models {
        let limits: Vec<_> = [
            ("context_window", "上下文"),
            ("max_input_tokens", "输入"),
            ("max_output_tokens", "输出"),
        ]
        .into_iter()
        .filter_map(|(k, label)| m[k].as_u64().map(|n| format!("{label}: {}", grouped(n))))
        .collect();
        out += &format!(
            "  {}  [{}]\n",
            m["id"].as_str().unwrap_or(""),
            if limits.is_empty() {
                "网关未提取到 token 上限".into()
            } else {
                limits.join(", ")
            }
        );
    }
    out
}
pub fn service_banner(port: u16, ansi: bool) -> String {
    let base = format!("http://127.0.0.1:{port}");
    let mut out = format!(
        "\n{}\n{}  {base}\n\n客户端配置地址（Base URL）\n  VS Code / OpenAI     {base}/v1\n  Codex                {base}/v1  （实验性支持）\n  Claude Code          {base}  （实验性支持）\n\n完整 API 地址\n",
        styled("CodeAgent Gateway", "1", ansi),
        styled("服务就绪", "32", ansi)
    );
    for (label, route) in [
        ("Chat Completions", "/v1/chat/completions"),
        ("Responses", "/v1/responses"),
        ("Messages", "/v1/messages"),
        ("Token count (估算)", "/v1/messages/count_tokens"),
        ("Models", "/v1/models"),
        ("Codex 模型目录", "/codex/models"),
    ] {
        out += &format!("  {label:<21}{base}{route}\n");
    }
    out += "\nAPI key：填写 local 即可，也接受其他任意值。\n按 Ctrl+C 停止。排障时使用 start --debug。\n\n";
    out
}
pub fn print_models(models: &[Value]) {
    print!("{}", model_listing(models, color(false)));
}
pub fn print_banner(port: u16) {
    print!("{}", service_banner(port, color(false)));
    let _ = io::stdout().flush();
}
pub fn error_text(e: &Error) -> String {
    let description = match e.code.as_str() {
        "upstream_error" => "上游服务返回错误",
        "upstream_connection_error" => "无法连接上游服务，请检查公司网络、代理和证书",
        "region_detection_failed" => "无法连接推理服务，请检查公司网络",
        "model_route_error" => "模型路由配置不可用，请刷新模型列表",
        "model_not_found" => "未找到该模型，请刷新模型列表并核对模型 ID",
        "login_required" => "需要登录，请运行 codeagent-gateway start",
        "rate_limit_error" => "当前并发请求已满，请稍后重试",
        "internal_error" => "网关发生内部错误",
        _ => return e.to_string(),
    };
    format!("{description} [{}]：{e}", e.code)
}
#[derive(Default)]
struct Fields {
    message: String,
    other: String,
}
impl Visit for Fields {
    fn record_debug(&mut self, field: &Field, value: &dyn fmt::Debug) {
        if field.name() == "message" {
            self.message = format!("{value:?}");
        } else {
            self.other += &format!(" {}={value:?}", field.name());
        }
    }
}
pub struct ConsoleFormatter {
    ansi: bool,
}
impl<S, N> FormatEvent<S, N> for ConsoleFormatter
where
    S: Subscriber + for<'a> LookupSpan<'a>,
    N: for<'a> FormatFields<'a> + 'static,
{
    fn format_event(
        &self,
        _: &FmtContext<'_, S, N>,
        mut writer: Writer<'_>,
        event: &Event<'_>,
    ) -> fmt::Result {
        let (label, code) = match *event.metadata().level() {
            tracing::Level::ERROR => ("错误", "31"),
            tracing::Level::WARN => ("警告", "33"),
            tracing::Level::DEBUG | tracing::Level::TRACE => ("调试", "36"),
            _ => ("信息", "36"),
        };
        let mut fields = Fields::default();
        event.record(&mut fields);
        writeln!(
            writer,
            "{} {}  {}{}",
            chrono::Local::now().format("%H:%M:%S"),
            styled(label, code, self.ansi),
            fields.message,
            fields.other
        )
    }
}
pub fn configure_logging(debug: bool) {
    tracing_subscriber::fmt()
        .with_env_filter(if debug {
            "codeagent_gateway=debug"
        } else {
            "codeagent_gateway=info"
        })
        .event_format(ConsoleFormatter { ansi: color(true) })
        .with_writer(io::stderr)
        .init();
}
pub struct RequestLog {
    id: String,
    started: tokio::time::Instant,
    finished: AtomicBool,
}
impl RequestLog {
    pub fn new(id: String, started: tokio::time::Instant) -> Self {
        Self {
            id,
            started,
            finished: AtomicBool::new(false),
        }
    }
    pub fn complete(&self, model: &str) {
        if !self.finished.swap(true, Ordering::Relaxed) {
            tracing::info!(
                "[{}] 完成 | 模型='{}' | {:.2}s",
                self.id,
                model.escape_debug(),
                self.started.elapsed().as_secs_f64()
            );
        }
    }
    pub fn count(&self, count: u64) {
        self.finished.store(true, Ordering::Relaxed);
        tracing::info!(
            "[{}] token 本地估算={}（非模型精确计数；仅供上下文规划）",
            self.id,
            count
        );
    }
    pub fn error(&self, e: &Error) {
        if !self.finished.swap(true, Ordering::Relaxed) {
            tracing::error!(
                "[{}] HTTP {} | {} | {:.2}s",
                self.id,
                e.status,
                error_text(e),
                self.started.elapsed().as_secs_f64()
            );
        }
    }
}
impl Drop for RequestLog {
    fn drop(&mut self) {
        if !self.finished.load(Ordering::Relaxed) {
            tracing::warn!(
                "[{}] 客户端已断开或请求超时 | {:.2}s",
                self.id,
                self.started.elapsed().as_secs_f64()
            );
        }
    }
}
