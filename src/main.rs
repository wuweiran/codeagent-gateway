use clap::{Parser, Subcommand};
use codeagent_gateway::{
    backend::Backend,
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
    let password = rpassword::prompt_password("W3 密码（直接回车使用浏览器登录）：")?;
    b.login(&account, &password).await?;
    println!("登录成功，状态已保存在本机。");
    Ok(())
}
async fn run(cli: Cli) -> Result<()> {
    if let Command::Init { region } = &cli.command {
        initialize(&cli.config, region)?;
        println!("已创建 {}", cli.config.display());
        return Ok(());
    }
    if matches!(cli.command, Command::Start { .. }) && !cli.config.exists() {
        initialize(&cli.config, "auto")?;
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
    println!("可用模型（{} 个）", models.len());
    for m in models {
        let limits: [(&str, &str); 3] = [
            ("context_window", "上下文"),
            ("max_input_tokens", "输入"),
            ("max_output_tokens", "输出"),
        ];
        let limits: Vec<_> = limits
            .into_iter()
            .filter_map(|(k, label)| m[k].as_u64().map(|n| format!("{label}: {n}")))
            .collect();
        println!(
            "  {} [{}]",
            m["id"].as_str().unwrap_or(""),
            if limits.is_empty() {
                "网关未提取到 token 上限".into()
            } else {
                limits.join(", ")
            }
        );
    }
    let port = config["port"].as_u64().unwrap_or(8787);
    let concurrent = config["max_concurrent"].as_u64().unwrap_or(3);
    require(
        (1024..=65535).contains(&port) && (1..=32).contains(&concurrent),
        "Invalid port or max_concurrent",
    )?;
    let router = codeagent_gateway::server::router(b, concurrent as usize)?;
    let listener =
        tokio::net::TcpListener::bind((std::net::Ipv4Addr::LOCALHOST, port as u16)).await?;
    println!(
        "\nCodeAgent Gateway {}\n服务就绪 http://127.0.0.1:{port}\n",
        env!("CARGO_PKG_VERSION")
    );
    for path in [
        "/v1/chat/completions",
        "/v1/responses",
        "/v1/messages",
        "/v1/messages/count_tokens",
        "/v1/models",
        "/codex/models",
    ] {
        println!("  http://127.0.0.1:{port}{path}");
    }
    println!("\nAPI key：填写 local 即可。按 Ctrl+C 停止。");
    axum::serve(listener, router)
        .with_graceful_shutdown(async {
            let _ = tokio::signal::ctrl_c().await;
        })
        .await
        .map_err(Error::from)
}
#[tokio::main]
async fn main() {
    let cli = Cli::parse();
    tracing_subscriber::fmt()
        .with_env_filter(if cli.debug {
            "codeagent_gateway=debug"
        } else {
            "codeagent_gateway=info"
        })
        .with_target(false)
        .init();
    if let Err(e) = run(cli).await {
        eprintln!("错误：{e}");
        std::process::exit(1);
    }
}
