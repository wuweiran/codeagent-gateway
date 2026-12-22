//! Optional configuration files and explicit command-line overrides.
use crate::error::{Error, Result, require};
use clap::Args;
use serde::Serialize;
use serde_json::{Value, json};
use std::{
    io::Write,
    path::{Path, PathBuf},
};

#[derive(Args, Default, Debug, Serialize)]
pub struct Overrides {
    #[arg(long, global = true, value_parser = ["auto", "yellow", "green"])]
    #[serde(skip_serializing_if = "Option::is_none")]
    #[arg(help = "服务区域（默认 auto）")]
    pub region: Option<String>,
    #[arg(long, global = true, value_parser = clap::value_parser!(u16).range(1024..))]
    #[serde(skip_serializing_if = "Option::is_none")]
    #[arg(help = "监听端口（默认 8787）")]
    pub port: Option<u16>,
    #[arg(long, global = true)]
    #[serde(skip_serializing_if = "Option::is_none")]
    #[arg(help = "单次网络操作超时秒数（默认 120）")]
    pub timeout: Option<f64>,
    #[arg(long, global = true)]
    #[serde(skip_serializing_if = "Option::is_none")]
    #[arg(help = "整个请求超时秒数（默认 600）")]
    pub request_timeout: Option<f64>,
    #[arg(long, global = true, value_parser = clap::value_parser!(u32).range(1..=32))]
    #[serde(skip_serializing_if = "Option::is_none")]
    #[arg(help = "最大并发请求数（默认 3）")]
    pub max_concurrent: Option<u32>,
    #[arg(long, global = true, value_parser = clap::value_parser!(u64).range(1..))]
    #[serde(skip_serializing_if = "Option::is_none")]
    #[arg(help = "客户端未指定时的输出 token 上限")]
    pub max_output_tokens: Option<u64>,
    #[arg(long, global = true, num_args = 0..=1, require_equals = true, default_missing_value = "true", action = clap::ArgAction::Set)]
    #[serde(skip_serializing_if = "Option::is_none")]
    #[arg(help = "使用环境代理；=false 可覆盖文件设置")]
    pub environment_proxy: Option<bool>,
    #[arg(long, global = true)]
    #[serde(skip_serializing_if = "Option::is_none")]
    #[arg(help = "自定义 CA 证书的 PEM 文件路径")]
    pub ca_file: Option<PathBuf>,
}
fn defaults() -> Value {
    json!({"region":"auto","port":8787,"timeout":120,"request_timeout":600,"max_concurrent":3,"environment_proxy":false})
}
fn extend(target: &mut Value, source: Value) {
    target
        .as_object_mut()
        .unwrap()
        .extend(source.as_object().unwrap().clone());
}
fn validate(config: &Value) -> Result<()> {
    require(
        matches!(config["region"].as_str(), Some("auto" | "yellow" | "green")),
        "region 应为 auto、yellow 或 green",
    )?;
    for (key, min, max) in [("port", 1024, 65535), ("max_concurrent", 1, 32)] {
        require(
            config[key]
                .as_u64()
                .is_some_and(|n| (min..=max).contains(&n)),
            format!("{key} 应为 {min}–{max} 的整数"),
        )?;
    }
    for (key, max) in [("timeout", 1800.), ("request_timeout", 86400.)] {
        require(
            config[key]
                .as_f64()
                .is_some_and(|n| n.is_finite() && n > 0. && n <= max),
            format!("{key} 应大于 0 且不超过 {max} 秒"),
        )?;
    }
    require(
        config["environment_proxy"].is_boolean(),
        "environment_proxy 应为 true 或 false",
    )?;
    if let Some(v) = config.get("max_output_tokens") {
        require(
            v.as_u64().is_some_and(|n| n > 0),
            "max_output_tokens 应为正整数",
        )?;
    }
    if let Some(v) = config.get("ca_file") {
        require(
            v.as_str().is_some_and(|s| !s.is_empty()),
            "ca_file 应为证书路径",
        )?;
    }
    Ok(())
}
fn format(path: &Path) -> Result<&str> {
    match path.extension().and_then(|s| s.to_str()) {
        Some("toml") => Ok("toml"),
        Some("json") => Ok("json"),
        _ => Err(Error::bad("配置文件扩展名应为 .toml 或 .json")),
    }
}
pub struct Loaded {
    pub value: Value,
    pub state_dir: PathBuf,
}
pub fn load(explicit: Option<&Path>, base: &Path, overrides: &Overrides) -> Result<Loaded> {
    let path = explicit
        .map(|p| {
            if p.is_absolute() {
                p.to_path_buf()
            } else {
                base.join(p)
            }
        })
        .or_else(|| {
            ["gateway.toml", "gateway.json"]
                .into_iter()
                .map(|n| base.join(n))
                .find(|p| p.exists())
        });
    let mut value = defaults();
    let state_dir = if let Some(path) = path {
        let kind = format(&path)?;
        let source = std::fs::read_to_string(&path)
            .map_err(|e| Error::bad(format!("无法读取配置文件 {}：{e}", path.display())))?;
        let parsed: Value = if kind == "toml" {
            let v: toml::Value = toml::from_str(&source).map_err(|e: toml::de::Error| {
                Error::bad(format!("TOML 配置格式错误：{}", e.message()))
            })?;
            serde_json::to_value(v)?
        } else {
            serde_json::from_str(&source)?
        };
        require(parsed.is_object(), "配置必须是一个对象")?;
        // Preserve the legacy nested region override when no top-level region exists.
        if parsed.get("region").is_none()
            && let Some(region) = parsed["w3"].get("region")
        {
            value["region"] = region.clone();
        }
        extend(&mut value, parsed);
        path.canonicalize()?.parent().unwrap().to_path_buf()
    } else {
        base.canonicalize()?
    };
    extend(&mut value, serde_json::to_value(overrides)?);
    validate(&value)?;
    Ok(Loaded { value, state_dir })
}
pub fn initialize(explicit: Option<&Path>, base: &Path, overrides: &Overrides) -> Result<PathBuf> {
    if explicit.is_none() {
        require(
            !["gateway.toml", "gateway.json"]
                .iter()
                .any(|n| base.join(n).exists()),
            "配置文件已存在，init 不会覆盖已有设置",
        )?;
    }
    let path = match explicit {
        Some(p) if p.is_absolute() => p.to_path_buf(),
        Some(p) => base.join(p),
        None => base.join("gateway.toml"),
    };
    let mut value = defaults();
    extend(&mut value, serde_json::to_value(overrides)?);
    validate(&value)?;
    let body = if format(&path)? == "json" {
        serde_json::to_string_pretty(&value)?
    } else {
        toml::to_string_pretty(&value).map_err(|e| Error::bad(e.to_string()))?
    };
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options.open(&path)?;
    file.write_all(body.as_bytes())?;
    file.write_all(b"\n")?;
    Ok(path)
}
