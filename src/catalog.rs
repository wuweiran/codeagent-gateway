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
fn nonempty(v: &Value) -> Option<&str> {
    v.as_str().map(str::trim).filter(|s| !s.is_empty())
}

pub fn display_name(model: &Value) -> &str {
    nonempty(&model["display_name"])
        .or_else(|| model["id"].as_str())
        .unwrap_or("")
}

pub fn agent_id(payload: Value) -> Result<String> {
    let data = business(payload)?;
    let agents = data["agents"]
        .as_array()
        .ok_or_else(|| Error::upstream("Unrecognized PromptCenter useragents response"))?;
    let mut ids = agents
        .iter()
        .filter(|a| a["alias"]["alias_en_us"] == "CodeAgentCLI")
        .filter_map(|a| nonempty(&a["agent_id"]));
    let id = ids
        .next()
        .ok_or_else(|| Error::upstream("CodeAgentCLI agent not found in PromptCenter"))?;
    if ids.any(|other| other != id) {
        return Err(Error::upstream(
            "Multiple CodeAgentCLI agents found; set w3.agent_id",
        ));
    }
    Ok(id.to_owned())
}

pub fn parse_agent(payload: Value) -> Result<(Vec<Value>, Value)> {
    let data = business(payload)?;
    let rows = data["gpts"]["models"]
        .as_array()
        .ok_or_else(|| Error::upstream("Missing gpts.models in Agent detail"))?;
    let mut models = Vec::new();
    let mut routes = json!({});
    for row in rows {
        let p = &row["model_parameters"];
        if !p.is_object() || p["display_enabled"] == false || p["enabled"] == false {
            continue;
        }
        let Some(id) = nonempty(&row["model_alias"]) else {
            continue;
        };
        let custom = object(&p["custom_config"]);
        let params = object(&custom["model_param"]);
        let mut defaults = json!({});
        for key in ["temperature", "top_p", "top_k", "tool_stream"] {
            let value = &params[key];
            if (key == "tool_stream" && value.is_boolean())
                || (key != "tool_stream" && value.is_number())
            {
                defaults[key] = value.clone();
            }
        }
        let mut config = json!({});
        for key in ["enable_thinking", "reasoning_effort", "route_models"] {
            if !custom[key].is_null() {
                config[key] = custom[key].clone();
            }
        }
        let inputs = if p["supports_images"] == true {
            vec!["text", "image"]
        } else {
            vec!["text"]
        };
        let mut model = json!({"id":id, "object":"model", "created":0, "owned_by":"codeagent-gateway",
            "modalities":{"input":inputs}});
        if let Some(name) = nonempty(&row["model_name"]) {
            model["display_name"] = name.into();
        }
        for key in ["enable_thinking", "reasoning_effort"] {
            if let Some(v) = config.get(key) {
                model[key] = v.clone();
            }
        }
        for (source, target) in [
            ("context_window", "context_window"),
            ("input_length", "max_input_tokens"),
            ("max_tokens", "max_output_tokens"),
        ] {
            let limit = p[source]
                .as_u64()
                .or_else(|| p[source].as_str()?.parse().ok());
            if let Some(n) = limit.filter(|n| *n > 0) {
                model[target] = n.into();
            }
        }
        if let Some(n) = model["context_window"].as_u64() {
            model["contextWindow"] = n.into();
        }
        config["model_param"] = defaults;
        routes[id] = config;
        models.push(model);
    }
    Ok((models, routes))
}

pub fn route_target(entry: &str, routes: &Value) -> Result<String> {
    if routes.is_null() {
        return Ok(entry.to_owned());
    }
    let decoded;
    let routes = if let Some(raw) = routes.as_str() {
        decoded = serde_json::from_str::<Value>(raw)
            .map_err(|_| Error::upstream("Invalid route_models JSON"))?;
        &decoded
    } else {
        routes
    };
    let entries = routes
        .as_array()
        .ok_or_else(|| Error::upstream("Invalid route_models"))?;
    if entries.is_empty() {
        return Ok(entry.to_owned());
    }
    ["large", "medium", "small"]
        .iter()
        .find_map(|level| {
            entries
                .iter()
                .filter(|r| r["model_level"] == *level)
                .find_map(|r| nonempty(&r["model_id"]))
        })
        .map(str::to_owned)
        .ok_or_else(|| Error::upstream("Auto model has no target"))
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
        let mut model=json!({"slug":row["id"],"display_name":display_name(row),"description":"CodeAgent gateway model","base_instructions":instructions,"model_messages":{"instructions_template":instructions},"supported_reasoning_levels":levels,"shell_type":"shell_command","visibility":"list","supported_in_api":true,"priority":i,"support_verbosity":false,"truncation_policy":{"mode":"tokens","limit":10000},"experimental_supported_tools":["request_user_input_async","send_message_to_user_async","clock"],"input_modalities":if inputs.is_empty(){vec!["text"]}else{inputs},"supports_search_tool":false,"use_responses_lite":false,"upgrade":null});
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn discovery_requires_unambiguous_cli_agent() {
        let first =
            json!({"alias":{"alias_en_us":"CodeAgentCLI"},"alias_en_us":null,"agent_id":"a"});
        let second = json!({"alias":{"alias_en_us":"CodeAgentCLI"},"agent_id":"b"});
        let other = json!({"alias":{"alias_en_us":"other"},"alias_en_us":"CodeAgentCLI","agent_id":"wrong"});
        assert_eq!(
            agent_id(json!({"total":2,"agents":[other,first]})).unwrap(),
            "a"
        );
        assert!(agent_id(json!({"agents":[first,second]})).is_err());
        assert!(agent_id(json!({"agents":[other]})).is_err());
        assert!(agent_id(json!({"success":false,"agents":[first]})).is_err());
    }

    #[test]
    fn agent_detail_requires_promptcenter_schema() {
        assert!(parse_agent(json!({"data":[{"id":"old"}]})).is_err());
        assert!(parse_agent(json!({"code":403,"data":{"gpts":{"models":[]}}})).is_err());
    }

    #[test]
    fn routes_prefer_large_and_never_select_classifier() {
        let judge = json!({"model_level":"classifier","model_id":"judge"});
        assert!(route_target("auto", &json!([judge])).is_err());
        let routes = json!([judge,{"model_level":"medium","model_id":"m"},{"model_level":"large","model_id":"l"}]);
        assert_eq!(route_target("auto", &routes).unwrap(), "l");
    }
}
