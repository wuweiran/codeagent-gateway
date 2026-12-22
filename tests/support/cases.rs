use codeagent_gateway::{
    error::Result,
    output::Output,
    protocol::{self, Request},
};
use serde_json::{Value, json};
pub fn run(v: Value) -> Result<Value> {
    match v["op"].as_str() {
        Some("parse") => {
            let r = protocol::parse(v["protocol"].as_str().unwrap(), v["raw"].clone())?;
            Ok(
                json!({"protocol":r.protocol,"model":r.model,"body":r.body,"stream":r.stream,"custom":r.custom}),
            )
        }
        Some("events") => {
            let r = &v["request"];
            let tools = r["body"]["tools"].as_array().cloned().unwrap_or_default();
            let selected = r["context"]["selected_tools"]
                .as_array()
                .cloned()
                .unwrap_or_else(|| {
                    tools
                        .iter()
                        .map(|t| t["function"]["name"].clone())
                        .collect()
                });
            let req = Request {
                protocol: r["protocol"].as_str().unwrap().into(),
                model: r["model"].as_str().unwrap().into(),
                body: r["body"].clone(),
                stream: r["stream"] == true,
                custom: r["custom"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .filter_map(|s| s.as_str().map(str::to_string))
                    .collect(),
                identities: serde_json::from_value(
                    r["context"]
                        .get("tool_identities")
                        .cloned()
                        .unwrap_or(json!({})),
                )?,
                selected: selected
                    .iter()
                    .filter_map(|s| s.as_str().map(str::to_string))
                    .collect(),
                options: r["context"]
                    .get("response_options")
                    .cloned()
                    .unwrap_or(json!({})),
                omit_thinking: r["context"]["omit_thinking"] == true,
                edits: r["context"]["applied_edits"]
                    .as_array()
                    .cloned()
                    .unwrap_or_default(),
            };
            let mut out = Output::new(req);
            let mut events = out.start()?;
            for c in v["chunks"].as_array().unwrap() {
                events.extend(out.chunk(c.clone())?);
            }
            events.extend(out.finish()?);
            Ok(json!({"result":out.result.unwrap(),"events":events}))
        }
        _ => unreachable!(),
    }
}
