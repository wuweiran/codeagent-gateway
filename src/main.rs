use clap::{Parser, Subcommand};
use codeagent_gateway::{
    backend::Backend,
    console,
    error::{Error, Result, require},
};
use serde_json::{Value, json};
use std::{
    io::{self, Write},
    path::{Path, PathBuf},
    sync::Arc,
};
#[derive(Parser)]
#[command(version, about = "CodeAgent 本地 API 网关")]
struct Cli {
    #[arg(long, default_value = "gateway.json", global = true)]
    config: PathBuf,
    #[arg(long, global = true)]
    debug: bool,
    #[command(subcommand)]
    command: Command,
}
#[derive(Subcommand)]
enum Command {
    Init {
        #[arg(long,default_value="auto",value_parser=["auto","yellow","green"])]
        region: String,
    },
    Start {
        #[arg(long)]
        account: Option<String>,
    },
    Login {
        #[arg(long)]
        account: Option<String>,
    },
    Models,
    Serve,
}
fn initialize(path: &Path, region: &str) -> Result<()> {
    if let Some(parent) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
        std::fs::create_dir_all(parent)?;
    }
    let mut opts = std::fs::OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
    }
    let mut file = opts.open(path)?;
    file.write_all(
        serde_json::to_string_pretty(
            &json!({"region":region,"port":8787,"timeout":120,"max_concurrent":3}),
        )?
        .as_bytes(),
    )?;
    file.write_all(b"\n")?;
    Ok(())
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
async fn run(cli: Cli) -> Result<()> {
    if let Command::Init { region } = &cli.command {
        initialize(&cli.config, region)?;
        console::status(
            "已创建",
            &format!("{}。下一步：codeagent-gateway start", cli.config.display()),
            "36",
        );
        return Ok(());
    }
    if matches!(cli.command, Command::Start { .. }) && !cli.config.exists() {
        initialize(&cli.config, "auto")?;
        console::status("已创建", &cli.config.display().to_string(), "36");
    }
    let config: Value = serde_json::from_slice(&std::fs::read(&cli.config)?)?;
    let dir = cli.config.canonicalize()?.parent().unwrap().to_path_buf();
    let b = Arc::new(Backend::new(config.clone(), &dir)?);
    match &cli.command {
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
                if let Command::Start { account } = &cli.command {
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
    console::configure_logging(cli.debug);
    if let Err(e) = run(cli).await {
        console::status("错误", &console::error_text(&e), "31");
        std::process::exit(1);
    }
}
