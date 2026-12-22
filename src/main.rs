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
#[derive(Parser)]
#[command(version, about = "CodeAgent 本地 API 网关")]
struct Cli {
    #[arg(long, global = true, help = "可选配置文件（TOML 或旧版 JSON）")]
    config: Option<PathBuf>,
    #[command(flatten)]
    overrides: Overrides,
    #[arg(long, global = true)]
    debug: bool,
    #[command(subcommand)]
    command: Option<Command>,
}
#[derive(Subcommand)]
enum Command {
    /// 按需生成 TOML 配置，不覆盖已有文件
    Init,
    /// 启动网关（省略子命令时的默认行为）
    Start {
        #[arg(long)]
        account: Option<String>,
    },
    /// 重新登录 W3 账号
    Login {
        #[arg(long)]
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
    if matches!(command, Command::Init) {
        let path = config::initialize(cli.config.as_deref(), &base, &cli.overrides)?;
        console::status("已创建", &path.display().to_string(), "36");
        return Ok(());
    }
    let loaded = config::load(cli.config.as_deref(), &base, &cli.overrides)?;
    let config = loaded.value;
    let b = Arc::new(Backend::new(config.clone(), &loaded.state_dir)?);
    match &command {
        Command::Login { account } => {
            login(&b, account.as_deref()).await?;
            println!(
                "{}",
                serde_json::to_string_pretty(&json!({"data":b.models(true).await?}))?
            );
            return Ok(());
        }
        Command::Models => {
            println!(
                "{}",
                serde_json::to_string_pretty(&json!({"data":b.models(true).await?}))?
            );
            return Ok(());
        }
        Command::Start { account } => {
            if let Err(e) = b.access().await {
                if e.code == "login_required" || matches!(e.status, 401 | 403) {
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
    let router = codeagent_gateway::server::router(b, concurrent as usize)?;
    let listener =
        tokio::net::TcpListener::bind((std::net::Ipv4Addr::LOCALHOST, port as u16)).await?;
    console::print_banner(port as u16);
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
