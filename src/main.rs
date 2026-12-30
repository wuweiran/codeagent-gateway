use clap::{Parser, Subcommand};
use codeagent_gateway::{
    backend::Backend,
    config::{self, Overrides},
    console,
    error::{Error, Result, require},
};
use serde_json::json;
use std::{
    io::{self, Write},
    path::PathBuf,
    sync::Arc,
};
#[cfg(windows)]
const CLI_NAME: &str = ".\\codeagent-gateway.exe";
#[cfg(not(windows))]
const CLI_NAME: &str = "./codeagent-gateway";

fn help_examples() -> String {
    format!(
        "快速开始：\n  {CLI_NAME}                         登录并启动；Windows 也可双击 exe\n  {CLI_NAME} start --port 9000       使用指定端口启动\n  {CLI_NAME} login                   重新登录\n  {CLI_NAME} models                  查看可用模型\n  {CLI_NAME} init                    按需生成 gateway.toml\n  {CLI_NAME} help start              查看启动命令的参数\n\n登录：输入 W3 账号；密码隐藏输入，直接回车使用浏览器登录。按 Ctrl+C 停止服务。\n默认地址：http://127.0.0.1:8787；客户端 API key 填 local。\n配置：无需配置文件。命令行参数 > 配置文件 > 内置默认值。\n自动查找 gateway.toml，其次 gateway.json；也可用 --config 指定文件。\nWindows 无参数启动在 exe 目录查找，其他情况在当前工作目录查找。"
    )
}

#[derive(Parser)]
#[command(version, about = "CodeAgent 本地 API 网关", after_help = help_examples())]
struct Cli {
    #[arg(long, global = true, help = "可选配置文件（TOML 或旧版 JSON）")]
    config: Option<PathBuf>,
    #[command(flatten)]
    overrides: Overrides,
    #[arg(long, global = true, help = "启用调试日志，便于排查错误")]
    debug: bool,
    #[command(subcommand)]
    command: Option<Command>,
}
#[derive(Subcommand)]
enum Command {
    /// 按需生成 TOML 配置，不覆盖已有文件
    Init,
    /// 启动网关（省略子命令时的默认行为）
    #[command(
        after_help = format!("复用已有登录状态；首次使用会提示登录。密码留空可使用浏览器登录。\n例如：{CLI_NAME} start --port 9000 --max-concurrent 4")
    )]
    Start {
        #[arg(long, help = "W3 账号；需要登录时，省略则交互输入")]
        account: Option<String>,
    },
    /// 重新登录 W3 账号
    #[command(
        after_help = "密码通过隐藏输入读取，不保存。直接回车使用浏览器登录，遇到 MFA 也转到浏览器。"
    )]
    Login {
        #[arg(long, help = "W3 账号；省略则交互输入")]
        account: Option<String>,
    },
    /// 查询可用模型
    Models,
    /// 使用已有登录会话启动服务
    Serve,
}
async fn login(b: &Backend, account: Option<&str>) -> Result<()> {
    let account = if let Some(a) = account {
        a.to_string()
    } else {
        print!("W3 账号：");
        io::stdout().flush()?;
        let mut a = String::new();
        io::stdin().read_line(&mut a)?;
        a.trim().into()
    };
    let password = console::password()?;
    b.login(&account, &password).await?;
    console::status("登录成功", "登录状态已保存在本机，不保存密码。", "32");
    Ok(())
}
async fn run(cli: Cli, base: PathBuf) -> Result<()> {
    let command = cli.command.unwrap_or(Command::Start { account: None });
    if matches!(command, Command::Start { .. } | Command::Serve) {
        println!("使用帮助：{CLI_NAME} --help；命令详情：{CLI_NAME} help start");
    }
    if matches!(command, Command::Init) {
        let path = config::initialize(cli.config.as_deref(), &base, &cli.overrides)?;
        console::status("已创建", &path.display().to_string(), "36");
        return Ok(());
    }
    let loaded = config::load(cli.config.as_deref(), &base, &cli.overrides)?;
    let config = loaded.value;
    let b = Arc::new(Backend::new(config.clone(), &loaded.state_dir)?);
    match &command {
        Command::Login { .. } | Command::Models => {
            if let Command::Login { account } = &command {
                login(&b, account.as_deref()).await?;
            }
            let mut models = b.models(true).await?;
            for model in &mut models {
                if let Some(fields) = model.as_object_mut() {
                    fields.remove("display_name");
                }
            }
            println!(
                "{}",
                serde_json::to_string_pretty(&json!({"data": models}))?
            );
            return Ok(());
        }
        Command::Start { account } => {
            if let Err(e) = b.access().await {
                if e.code == "login_required" || e.status == 401 {
                    login(&b, account.as_deref()).await?;
                } else {
                    return Err(e);
                }
            }
        }
        _ => {}
    }
    let models = match b.models(true).await {
        Ok(m) => m,
        Err(e) => {
            if e.status == 401 {
                if let Command::Start { account } = &command {
                    login(&b, account.as_deref()).await?;
                    b.models(true).await?
                } else {
                    return Err(e);
                }
            } else {
                return Err(e);
            }
        }
    };
    require(!models.is_empty(), "当前账号没有可用模型")?;
    console::print_models(&models);
    let port = config["port"].as_u64().unwrap_or(8787);
    let concurrent = config["max_concurrent"].as_u64().unwrap_or(3);
    require(
        (1024..=65535).contains(&port) && (1..=32).contains(&concurrent),
        "Invalid port or max_concurrent",
    )?;
    let router = codeagent_gateway::server::router(b.clone(), concurrent as usize)?;
    let listener =
        tokio::net::TcpListener::bind((std::net::Ipv4Addr::LOCALHOST, port as u16)).await?;
    console::print_banner(port as u16);
    tokio::spawn(async move { b.maintain_session().await });
    axum::serve(listener, router)
        .with_graceful_shutdown(async {
            let _ = tokio::signal::ctrl_c().await;
            println!();
            console::status("已停止", "网关已关闭。", "36");
        })
        .await
        .map_err(Error::from)
}
#[tokio::main]
async fn main() {
    let cli = Cli::parse();
    #[cfg(windows)]
    let double_click = std::env::args_os().len() == 1;
    let base = std::env::current_dir();
    #[cfg(windows)]
    let base = if double_click {
        std::env::current_exe().and_then(|exe| {
            exe.parent()
                .map(PathBuf::from)
                .ok_or_else(|| io::Error::other("无法定位程序目录"))
        })
    } else {
        base
    };
    console::configure_logging(cli.debug);
    let result = match base {
        Ok(base) => run(cli, base).await,
        Err(e) => Err(Error::from(e)),
    };
    if let Err(e) = result {
        console::status("错误", &console::error_text(&e), "31");
        #[cfg(windows)]
        if double_click {
            eprint!("按回车关闭窗口……");
            let _ = io::stderr().flush();
            let _ = io::stdin().read_line(&mut String::new());
        }
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn flags_work_before_and_after_commands() {
        let cli = Cli::try_parse_from([
            "gateway",
            "--port",
            "9001",
            "start",
            "--region",
            "green",
            "--environment-proxy=false",
            "--timeout",
            "30",
            "--request-timeout",
            "300",
            "--max-concurrent",
            "4",
            "--max-output-tokens",
            "8192",
            "--ca-file",
            "ca.pem",
        ])
        .unwrap();
        assert_eq!(cli.overrides.port, Some(9001));
        assert_eq!(cli.overrides.region.as_deref(), Some("green"));
        assert_eq!(cli.overrides.environment_proxy, Some(false));
        assert_eq!(cli.overrides.timeout, Some(30.));
        assert_eq!(cli.overrides.request_timeout, Some(300.));
        assert_eq!(cli.overrides.max_concurrent, Some(4));
        assert_eq!(cli.overrides.max_output_tokens, Some(8192));
        assert_eq!(cli.overrides.ca_file, Some(PathBuf::from("ca.pem")));
        assert_eq!(
            Cli::try_parse_from(["gateway", "--environment-proxy"])
                .unwrap()
                .overrides
                .environment_proxy,
            Some(true)
        );
        assert!(Cli::try_parse_from(["gateway", "--port", "0"]).is_err());
        assert!(Cli::try_parse_from(["gateway", "--max-concurrent", "0"]).is_err());
        let init = Cli::try_parse_from(["gateway", "init", "--region", "green"]).unwrap();
        assert!(matches!(init.command, Some(Command::Init)));
        assert_eq!(init.overrides.region.as_deref(), Some("green"));
    }

    #[test]
    fn optional_command_preserves_explicit_commands_and_flags() {
        assert!(Cli::try_parse_from(["gateway"]).unwrap().command.is_none());
        let cli = Cli::try_parse_from(["gateway", "--config", "custom.json", "--debug"]).unwrap();
        assert!(cli.command.is_none());
        assert!(cli.debug);
        assert_eq!(cli.config, Some(PathBuf::from("custom.json")));
        assert!(matches!(
            Cli::try_parse_from(["gateway", "start"]).unwrap().command,
            Some(Command::Start { .. })
        ));
        assert!(matches!(
            Cli::try_parse_from(["gateway", "models"]).unwrap().command,
            Some(Command::Models)
        ));
        assert!(Cli::try_parse_from(["gateway", "unknown"]).is_err());
    }
}
