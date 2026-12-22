use codeagent_gateway::config::{self, Overrides};
use serde_json::json;
use std::path::PathBuf;
struct Temp(PathBuf);
impl Temp {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("gateway-config-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir(&path).unwrap();
        Self(path)
    }
}
impl Drop for Temp {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}
#[test]
fn defaults_require_no_configuration_file() {
    let dir = Temp::new();
    let loaded = config::load(None, &dir.0, &Overrides::default()).unwrap();
    assert_eq!(loaded.value["port"], 8787);
    assert_eq!(loaded.value["region"], "auto");
    assert_eq!(loaded.state_dir, dir.0.canonicalize().unwrap());
    assert_eq!(std::fs::read_dir(&dir.0).unwrap().count(), 0);
    assert!(
        config::load(
            Some(std::path::Path::new("missing.toml")),
            &dir.0,
            &Overrides::default()
        )
        .is_err()
    );
}
#[test]
fn toml_and_cli_precedence_preserves_legacy_and_session_location() {
    let dir = Temp::new();
    std::fs::write(
        dir.0.join("gateway.json"),
        r#"{"port":9000,"w3":{"region":"green"}}"#,
    )
    .unwrap();
    let legacy = config::load(None, &dir.0, &Overrides::default()).unwrap();
    assert_eq!(legacy.value["port"], 9000);
    assert_eq!(legacy.value["region"], "green");
    std::fs::write(dir.0.join("gateway.toml"), "port = 9001\nenvironment_proxy = true\n[models]\npublic = 'actual'\n[w3]\napi_base = 'https://example.test'\n").unwrap();
    let loaded = config::load(
        None,
        &dir.0,
        &Overrides {
            port: Some(9002),
            environment_proxy: Some(false),
            ..Default::default()
        },
    )
    .unwrap();
    assert_eq!(loaded.value["port"], 9002);
    assert_eq!(loaded.value["environment_proxy"], false);
    assert_eq!(loaded.value["models"], json!({"public":"actual"}));
    assert_eq!(loaded.value["w3"]["api_base"], "https://example.test");
    assert_eq!(loaded.state_dir, legacy.state_dir);
    let explicit = config::load(
        Some(std::path::Path::new("gateway.json")),
        &dir.0,
        &Overrides::default(),
    )
    .unwrap();
    assert_eq!(explicit.value["port"], 9000);
}
#[test]
fn invalid_config_does_not_fall_back_silently() {
    let dir = Temp::new();
    for bad in [
        "port = 'wrong'",
        "timeout = nan",
        "timeout = -1",
        "max_concurrent = 0",
        "environment_proxy = 'true'",
        "max_output_tokens = 0",
        "not valid toml",
    ] {
        std::fs::write(dir.0.join("gateway.toml"), bad).unwrap();
        assert!(
            config::load(None, &dir.0, &Overrides::default()).is_err(),
            "{bad}"
        );
    }
}
#[test]
fn init_is_optional_and_never_overwrites_existing_configuration() {
    let dir = Temp::new();
    let overrides = Overrides {
        port: Some(9002),
        region: Some("green".into()),
        ..Default::default()
    };
    let path = config::initialize(None, &dir.0, &overrides).unwrap();
    assert_eq!(path.file_name().unwrap(), "gateway.toml");
    let before = std::fs::read(&path).unwrap();
    assert!(config::initialize(None, &dir.0, &Overrides::default()).is_err());
    assert_eq!(std::fs::read(&path).unwrap(), before);
    assert_eq!(
        config::load(None, &dir.0, &Overrides::default())
            .unwrap()
            .value["port"],
        9002
    );
    std::fs::remove_file(path).unwrap();
    let legacy = config::initialize(
        Some(std::path::Path::new("gateway.json")),
        &dir.0,
        &overrides,
    )
    .unwrap();
    assert!(serde_json::from_slice::<serde_json::Value>(&std::fs::read(legacy).unwrap()).is_ok());
    assert!(config::initialize(None, &dir.0, &Overrides::default()).is_err());
}
