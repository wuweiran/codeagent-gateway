use crate::error::{Error, Result, object};
use serde_json::{Value, json};
pub fn business(payload: Value) -> Result<Value> {
    let code = payload
        .get("code")
        .or(payload.get("statusCode"))
        .map(|v| v.as_str().map(str::to_owned).unwrap_or(v.to_string()))
        .unwrap_or_default()
        .to_uppercase();
    if !payload.is_object()
        || payload["success"] == false
        || !payload["error"].is_null()
        || matches!(
            code.as_str(),
            "ERROR" | "FAIL" | "FAILED" | "UNAUTHORIZED" | "FORBIDDEN"
        )
        || code.parse::<u16>().is_ok_and(|v| (400..600).contains(&v))
    {
        return Err(Error::upstream(
            "W3 rejected the request; check account and service permissions",
        ));
    }
    Ok(payload.get("data").cloned().unwrap_or(payload))
}
pub fn parse(payload: Value) -> Result<(Vec<Value>, Value)> {
    let data = if payload.is_object() {
        business(payload)?
    } else {
        payload
    };
    let rows = data
        .as_array()
        .or_else(|| data["models"].as_array())
        .or_else(|| data["list"].as_array())
        .ok_or_else(|| Error::upstream("Unrecognized W3 model catalog"))?;
    let mut out = vec![];
    let mut routes = json!({});
    for row in rows {
        let id = row.as_str().or_else(|| {
            ["modelId", "model", "name", "id"]
                .iter()
                .find_map(|k| row[*k].as_str().filter(|s| !s.is_empty()))
        });
        let Some(id) = id.filter(|s| !s.trim().is_empty()) else {
            continue;
        };
        let mut model =
            json!({"id":id,"object":"model","created":0,"owned_by":"codeagent-gateway"});
        if row.is_object() {
            routes[id] = row.clone();
            let custom = object(&row["customConfig"]);
            for key in ["enable_thinking", "reasoning_effort"] {
                if !custom[key].is_null() {
                    model[key] = custom[key].clone();
                }
            }
            for (target, keys) in [
                (
                    "context_window",
                    vec![
                        "context",
                        "contextWindow",
                        "context_window",
                        "context_length",
                    ],
                ),
                (
                    "max_input_tokens",
                    vec!["input", "maxInputTokens", "max_input_tokens"],
                ),
                (
                    "max_output_tokens",
                    vec![
                        "output",
                        "maxOutputTokens",
                        "max_output_tokens",
                        "maxTokens",
                    ],
                ),
            ] {
                'sources: for source in [row, &custom] {
                    for key in &keys {
                        let value = source[*key]
                            .as_u64()
                            .or_else(|| source[*key].as_str().and_then(|s| s.parse().ok()));
                        if let Some(n) = value.filter(|n| *n > 0) {
                            model[target] = n.into();
                            break 'sources;
                        }
                    }
                }
            }
            if !model["context_window"].is_null() {
                model["contextWindow"] = model["context_window"].clone();
            }
            for key in ["vision", "modalities"] {
                if let Some(v) = row.get(key) {
                    model[key] = v.clone();
                }
            }
        }
        out.push(model);
    }
    if !rows.is_empty() && out.is_empty() {
        return Err(Error::upstream("Model catalog contains no valid IDs"));
    }
    Ok((out, routes))
}
pub fn codex(rows: &[Value]) -> Value {
    let instructions = include_str!("../assets/codex_instructions.md");
    let models:Vec<Value>=rows.iter().enumerate().map(|(i,row)|{
        let switch=row["enable_thinking"].as_bool();let effort=row["reasoning_effort"].as_str();let mut levels=vec![];
        if switch.is_some(){levels.push(json!({"effort":"none","description":"关闭思考"}));}
        if let Some(e)=effort.filter(|e|matches!(*e,"minimal"|"low"|"medium"|"high"|"xhigh")){levels.push(json!({"effort":e,"description":format!("上游声明的默认推理强度：{e}")}));}
        if effort==Some("none")&&levels.is_empty(){levels.push(json!({"effort":"none","description":"上游声明的默认推理强度：none"}));}
        if switch==Some(true)&&!levels.iter().any(|v|v["effort"]!="none"){levels.clear();}
        let modalities=object(&row["modalities"]);let inputs:Vec<&str>=["text","image"].into_iter().filter(|s|modalities["input"].as_array().is_some_and(|a|a.iter().any(|v|v==s))).collect();
        let mut model=json!({"slug":row["id"],"display_name":row["id"],"description":"CodeAgent gateway model","base_instructions":instructions,"model_messages":{"instructions_template":instructions},"supported_reasoning_levels":levels,"shell_type":"shell_command","visibility":"list","supported_in_api":true,"priority":i,"support_verbosity":false,"truncation_policy":{"mode":"tokens","limit":10000},"experimental_supported_tools":["request_user_input_async","send_message_to_user_async","clock"],"input_modalities":if inputs.is_empty(){vec!["text"]}else{inputs},"supports_search_tool":false,"use_responses_lite":false,"upgrade":null});
        if switch==Some(false){model["default_reasoning_level"]="none".into();}else if let Some(e)=effort.filter(|e|matches!(*e,"none"|"minimal"|"low"|"medium"|"high"|"xhigh")&&!(switch==Some(true)&&*e=="none")){model["default_reasoning_level"]=e.into();}
        if let Some(n)=row["context_window"].as_u64(){model["context_window"]=n.into();}
        let ninety_percent = |n: u64| (u128::from(n) * 9 / 10) as u64;
        if let Some(input_limit) = row["max_input_tokens"].as_u64().filter(|n| *n > 0) {
            let limit = ninety_percent(input_limit);
            let default_limit = row["context_window"].as_u64().filter(|n| *n > 0).map(ninety_percent);
            if limit > 0 && default_limit.is_none_or(|default| limit < default) {
                model["auto_compact_token_limit"] = limit.into();
            }
        }
        model
    }).collect();
    json!({"models":models})
}
