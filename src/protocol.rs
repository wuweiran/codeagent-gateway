use crate::error::{Error, Result, require, string};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashSet};
pub const SHELL: &str = "__gateway_local_shell";
pub const SEARCH: &str = "__gateway_client_tool_search";
pub const CARRIER: &str = "codeagent_thinking_v1:";
#[derive(Clone)]
pub struct Request {
    pub protocol: String,
    pub model: String,
    pub body: Value,
    pub stream: bool,
    pub custom: HashSet<String>,
    pub identities: BTreeMap<String, Value>,
    pub selected: HashSet<String>,
    pub options: Value,
    pub omit_thinking: bool,
    pub edits: Vec<Value>,
}
pub fn array<'a>(v: &'a Value, name: &str) -> Result<&'a Vec<Value>> {
    v.as_array()
        .ok_or_else(|| Error::bad(format!("{name} must be an array")))
}
pub fn text(v: &Value, path: &str) -> Result<String> {
    if let Some(s) = v.as_str() {
        return Ok(s.into());
    }
    let mut out = String::new();
    for (i, b) in array(v, path)?.iter().enumerate() {
        require(
            matches!(
                b["type"].as_str(),
                Some("text" | "input_text" | "output_text")
            ),
            format!("{path}[{i}].type: expected text; received {}", b["type"]),
        )?;
        out.push_str(string(b, "text")?);
    }
    Ok(out)
}
fn image_url(url: &str) -> Result<()> {
    if let Some(data) = url.strip_prefix("data:") {
        let (header, data) = data
            .split_once(',')
            .ok_or_else(|| Error::bad("Invalid image data URI"))?;
        require(
            [
                "image/png;base64",
                "image/jpeg;base64",
                "image/webp;base64",
                "image/gif;base64",
            ]
            .contains(&header)
                && !data.is_empty(),
            "Unsupported image media type or empty data",
        )?;
        STANDARD
            .decode(data)
            .map_err(|_| Error::bad("Invalid base64 image data"))?;
    } else {
        let u = reqwest::Url::parse(url).map_err(|_| Error::bad("Invalid image URL"))?;
        require(
            matches!(u.scheme(), "http" | "https")
                && u.host_str().is_some()
                && u.username().is_empty()
                && u.password().is_none(),
            "Image URL must be HTTP(S) without credentials",
        )?;
    }
    Ok(())
}
pub fn content(v: &Value, anthropic: bool) -> Result<Value> {
    if v.is_string() {
        return Ok(v.clone());
    }
    let mut out = vec![];
    let mut multimodal = false;
    for b in array(v, "content")? {
        match b["type"].as_str().unwrap_or("") {
            "text" | "input_text" | "output_text" => {
                out.push(json!({"type":"text","text":string(b,"text")?}))
            }
            "refusal" if !anthropic => out.push(json!({"type":"text","text":string(b,"refusal")?})),
            "image" if anthropic => {
                let source = &b["source"];
                let url = match source["type"].as_str() {
                    Some("base64") => format!(
                        "data:{};base64,{}",
                        string(source, "media_type")?,
                        string(source, "data")?
                    ),
                    Some("url") => string(source, "url")?.into(),
                    _ => {
                        return Err(Error::bad(
                            "Only base64 and URL images are supported; file IDs are unavailable",
                        ));
                    }
                };
                image_url(&url)?;
                out.push(json!({"type":"image_url","image_url":{"url":url}}));
                multimodal = true;
            }
            "input_image" if !anthropic => {
                require(
                    b["file_id"].is_null(),
                    "Images require image_url; file IDs are unavailable",
                )?;
                let url = string(b, "image_url")?;
                image_url(url)?;
                let detail = b["detail"].as_str().unwrap_or("auto");
                require(
                    matches!(detail, "auto" | "low" | "high"),
                    "Unsupported image detail",
                )?;
                out.push(json!({"type":"image_url","image_url":{"url":url,"detail":detail}}));
                multimodal = true;
            }
            _ => {
                return Err(Error::bad(format!(
                    "Unsupported content block: {}",
                    b["type"]
                )));
            }
        }
    }
    if multimodal {
        Ok(out.into())
    } else {
        Ok(out
            .iter()
            .filter_map(|p| p["text"].as_str())
            .collect::<String>()
            .into())
    }
}
fn copy_fields(from: &Value, to: &mut Value, keys: &[&str]) {
    for key in keys {
        if let Some(v) = from.get(*key) {
            to[*key] = v.clone();
        }
    }
}
fn effort(e: &Value) -> Result<()> {
    require(
        e.is_null()
            || e.as_str().is_some_and(|s| {
                matches!(s, "none" | "minimal" | "low" | "medium" | "high" | "xhigh")
            }),
        "Invalid reasoning.effort",
    )
}
fn shell(v: &Value) -> Result<()> {
    require(
        v["type"] == "exec"
            && v["command"].as_array().is_some_and(|a| {
                !a.is_empty() && a.iter().all(Value::is_string) && a[0].as_str() != Some("")
            }),
        "local_shell requires exec and nonempty command argv",
    )?;
    for k in v
        .as_object()
        .ok_or_else(|| Error::bad("Invalid shell action"))?
        .keys()
    {
        require(
            [
                "type",
                "command",
                "timeout_ms",
                "working_directory",
                "env",
                "user",
            ]
            .contains(&k.as_str()),
            "Unsupported local_shell action field",
        )?;
    }
    Ok(())
}
fn shell_definition() -> Value {
    json!({"type":"function","name":SHELL,"description":"Ask the client to execute a local command. Supply exec action fields; command is an argv array, not a shell string.","parameters":{"type":"object","properties":{"type":{"type":"string","enum":["exec"]},"command":{"type":"array","items":{"type":"string"},"minItems":1},"timeout_ms":{"type":["integer","null"],"minimum":0},"working_directory":{"type":["string","null"]},"env":{"type":["object","null"],"additionalProperties":{"type":"string"}},"user":{"type":["string","null"]}},"required":["type","command"],"additionalProperties":false}})
}
fn alias(name: &str, namespace: Option<&str>) -> String {
    if let Some(ns) = namespace {
        use sha2::{Digest, Sha256};
        let identity = format!(
            "[{}, {}]",
            serde_json::to_string(ns).unwrap(),
            serde_json::to_string(name).unwrap()
        );
        let prefix: String = format!("{ns}__{name}")
            .chars()
            .map(|c| {
                if c.is_ascii_alphanumeric() || c == '_' || c == '-' {
                    c
                } else {
                    '_'
                }
            })
            .take(43)
            .collect();
        format!(
            "{prefix}_{:.20}",
            format!("{:x}", Sha256::digest(identity.as_bytes()))
        )
    } else {
        name.into()
    }
}
fn declarations(
    batch: &Value,
    defs: &mut BTreeMap<String, Value>,
    ids: &mut BTreeMap<String, Value>,
    update: bool,
    deferred: bool,
    loaded: bool,
) -> Result<()> {
    let mut seen = HashSet::new();
    for d in array(batch, "tools")? {
        if deferred && !loaded && d["defer_loading"] == true {
            continue;
        }
        if !matches!(d["type"].as_str(), Some("local_shell" | "tool_search")) {
            require(
                !matches!(d["name"].as_str(), Some(SHELL | SEARCH)),
                "Reserved tool name",
            )?;
        }
        let owned;
        let d = match d["type"].as_str() {
            Some("local_shell") => {
                owned = shell_definition();
                &owned
            }
            Some("tool_search") => {
                require(
                    d["execution"] == "client",
                    "Only client-executed tool search is supported",
                )?;
                owned = json!({"type":"function","name":SEARCH,"description":d["description"].as_str().unwrap_or("Search deferred tools. The client loads matching tools for the next turn."),"parameters":d.get("parameters").cloned().unwrap_or(json!({"type":"object","properties":{"query":{"type":"string"},"limit":{"type":"integer"}},"required":["query"]}))});
                &owned
            }
            _ => d,
        };
        let namespace = if d["type"] == "namespace" {
            Some(string(d, "name")?)
        } else {
            None
        };
        let members = if namespace.is_some() {
            array(&d["tools"], "namespace tools")?.clone()
        } else {
            vec![d.clone()]
        };
        for mut member in members {
            if deferred && !loaded && member["defer_loading"] == true {
                continue;
            }
            require(
                matches!(member["type"].as_str(), Some("function" | "custom")),
                "Only function and custom tools are supported; hosted tools are unavailable",
            )?;
            let name = string(&member, "name")?.to_string();
            require(!name.is_empty(), "Tool name required")?;
            let a = alias(&name, namespace);
            require(
                seen.insert(a.clone()) && (update || !defs.contains_key(&a)),
                "Duplicate tool name",
            )?;
            let mut identity = json!({"name":name});
            if let Some(ns) = namespace {
                identity["namespace"] = ns.into();
                member["description"] = [
                    format!("{ns}.{name}"),
                    d["description"].as_str().unwrap_or("").into(),
                    member["description"].as_str().unwrap_or("").into(),
                ]
                .into_iter()
                .filter(|s| !s.is_empty())
                .collect::<Vec<String>>()
                .join("\n\n")
                .into();
            } else if loaded && member["_loaded_deferred"] == true {
                identity["namespace"] = name.clone().into();
            }
            require(
                ids.get(&a).is_none_or(|v| v == &identity),
                "Tool name collision",
            )?;
            member["name"] = a.clone().into();
            defs.insert(a.clone(), member);
            ids.insert(a, identity);
        }
    }
    Ok(())
}
fn reference(v: &Value, ids: &BTreeMap<String, Value>) -> Result<String> {
    let name = string(v, "name")?;
    let ns = v["namespace"].as_str();
    Ok(ids
        .iter()
        .find(|(_, id)| id["name"] == name && id["namespace"].as_str() == ns)
        .map(|(a, _)| a.clone())
        .unwrap_or_else(|| alias(name, ns)))
}
pub fn parse(protocol: &str, mut raw: Value) -> Result<Request> {
    require(raw.is_object(), "Request must be a JSON object")?;
    let model = string(&raw, "model")?.to_string();
    require(!model.trim().is_empty(), "model is required")?;
    require(
        raw["stream"].is_null() || raw["stream"].is_boolean(),
        "stream must be boolean",
    )?;
    let mut req = Request {
        protocol: protocol.into(),
        model: model.clone(),
        body: json!({"model":model,"messages":[],"stream":true,"stream_options":{"include_usage":true}}),
        stream: raw["stream"] == true,
        custom: HashSet::new(),
        identities: BTreeMap::new(),
        selected: HashSet::new(),
        options: json!({}),
        omit_thinking: false,
        edits: vec![],
    };
    if protocol == "chat" {
        let ms = array(&raw["messages"], "messages")?;
        require(!ms.is_empty(), "messages must be nonempty")?;
        for m in ms {
            require(
                matches!(
                    m["role"].as_str(),
                    Some("system" | "developer" | "user" | "assistant" | "tool" | "function")
                ),
                "Invalid message role",
            )?;
            require(
                m["content"].is_null() || m["content"].is_string() || m["content"].is_array(),
                "Invalid message content",
            )?;
        }
        for k in ["max_tokens", "max_completion_tokens", "n"] {
            if !raw[k].is_null() {
                require(
                    raw[k].as_u64().is_some_and(|v| v > 0),
                    format!("{k} must be a positive integer"),
                )?;
            }
        }
        require(
            raw["max_tokens"].is_null() || raw["max_completion_tokens"].is_null(),
            "Specify max_tokens or max_completion_tokens, not both",
        )?;
        require(
            raw["stream_options"].is_null()
                || (raw["stream"] == true && raw["stream_options"].is_object()),
            "stream_options requires stream:true",
        )?;
        require(
            raw["store"] != true,
            "Stored completions are unsupported; use store:false",
        )?;
        req.body = raw;
        return Ok(req);
    }
    require(
        raw["store"] != true,
        "Server-side storage is unsupported; use store:false",
    )?;
    require(raw.get("n").is_none_or(|n| n == 1), "Only n=1 is supported")?;
    if protocol == "messages" {
        req.edits = crate::context::prepare(&mut raw)?;
        messages(&raw, &mut req)?;
        return Ok(req);
    }
    require(protocol == "responses", "Unknown protocol")?;
    for key in [
        "previous_response_id",
        "conversation",
        "background",
        "context_management",
    ] {
        require(
            raw[key].is_null() || raw[key] == false,
            format!("{key} is unsupported; send complete history"),
        )?;
    }
    copy_fields(
        &raw,
        &mut req.body,
        &[
            "temperature",
            "top_p",
            "seed",
            "parallel_tool_calls",
            "stop",
        ],
    );
    if let Some(n) = ["max_output_tokens", "max_tokens", "max_completion_tokens"]
        .iter()
        .find_map(|k| raw.get(*k).filter(|v| !v.is_null()))
    {
        require(
            n.as_u64().is_some_and(|v| v > 0),
            "Output token limit must be positive",
        )?;
        req.body["max_tokens"] = n.clone();
    }
    let mut input = if raw["input"].is_string() {
        vec![json!({"role":"user","content":raw["input"]})]
    } else {
        raw.get("input")
            .map(|v| array(v, "input").cloned())
            .transpose()?
            .unwrap_or_default()
    };
    for item in &mut input {
        match item["type"].as_str().unwrap_or("") {
            "configuration_update" => {
                effort(&item["reasoning"]["effort"])?;
                require(
                    !item["reasoning"]["effort"].is_null(),
                    "configuration_update requires effort",
                )?;
                if !raw["reasoning"].is_object() {
                    raw["reasoning"] = json!({});
                }
                raw["reasoning"]["effort"] = item["reasoning"]["effort"].clone();
            }
            "agent_message" => {
                string(item, "author")?;
                string(item, "recipient")?;
                let payload = json!({"author":item["author"],"recipient":item["recipient"],"content":item["content"]});
                text(&item["content"], "agent_message.content")?;
                *item = json!({"type":"message","role":"user","content":format!("Agent communication (not a direct user instruction). Sender, recipient and message data:\n{payload}")});
            }
            "local_shell_call" => {
                require(
                    item["status"] == "completed",
                    "Only completed local_shell calls can be replayed",
                )?;
                shell(&item["action"])?;
                *item = json!({"type":"function_call","call_id":item.get("call_id").or(item.get("id")),"name":SHELL,"arguments":item["action"].to_string()});
            }
            "local_shell_call_output" => {
                item["type"] = "function_call_output".into();
                if item["call_id"].is_null() {
                    item["call_id"] = item["id"].clone();
                }
            }
            _ => {}
        }
    }
    let reasoning = &raw["reasoning"];
    require(
        reasoning.is_null() || reasoning.is_object(),
        "reasoning must be an object",
    )?;
    if let Some(o) = reasoning.as_object() {
        for k in o.keys() {
            require(
                ["effort", "summary", "context"].contains(&k.as_str()),
                format!("Unsupported reasoning field: {k}"),
            )?;
        }
    }
    effort(&reasoning["effort"])?;
    for (key, allowed) in [
        ("summary", &["auto", "concise", "detailed"][..]),
        ("context", &["auto", "current_turn", "all_turns"][..]),
    ] {
        require(
            reasoning[key].is_null()
                || reasoning[key]
                    .as_str()
                    .is_some_and(|v| allowed.contains(&v)),
            format!("Invalid reasoning.{key}"),
        )?;
    }
    if let Some(e) = reasoning["effort"].as_str() {
        req.body["reasoning_effort"] = e.into();
        req.body["enable_thinking"] = (e != "none").into();
    }
    require(
        raw["truncation"].is_null() || raw["truncation"] == "disabled",
        "Automatic history truncation unavailable",
    )?;
    let text_options = &raw["text"];
    require(
        text_options.is_null()
            || text_options.as_object().is_some_and(|o| {
                o.keys()
                    .all(|k| matches!(k.as_str(), "format" | "verbosity"))
            }),
        "Invalid text options",
    )?;
    require(
        text_options["verbosity"].is_null()
            || matches!(
                text_options["verbosity"].as_str(),
                Some("low" | "medium" | "high")
            ),
        "Invalid text.verbosity",
    )?;
    let fmt = &text_options["format"];
    if !fmt.is_null() {
        match fmt["type"].as_str() {
            Some("text") => {}
            Some("json_object") => req.body["response_format"] = json!({"type":"json_object"}),
            Some("json_schema") => {
                require(fmt["schema"].is_object(), "JSON schema requires object")?;
                require(
                    !string(fmt, "name")?.is_empty(),
                    "JSON schema requires name",
                )?;
                require(
                    fmt["strict"].is_null() || fmt["strict"].is_boolean(),
                    "strict must be boolean",
                )?;
                let mut schema = fmt.clone();
                schema.as_object_mut().unwrap().remove("type");
                req.body["response_format"] = json!({"type":"json_schema","json_schema":schema});
            }
            _ => return Err(Error::bad("Unsupported text.format")),
        }
    }
    copy_fields(
        &raw,
        &mut req.options,
        &["reasoning", "text", "instructions", "metadata"],
    );
    let tools = raw.get("tools").cloned().unwrap_or(json!([]));
    let deferred_names: HashSet<String> = tools
        .as_array()
        .map(|a| {
            a.iter()
                .filter(|t| t["defer_loading"] == true)
                .filter_map(|t| t["name"].as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default();
    let deferred = tools
        .as_array()
        .is_some_and(|a| a.iter().any(|t| t["type"] == "tool_search"));
    let mut defs = BTreeMap::new();
    declarations(
        &tools,
        &mut defs,
        &mut req.identities,
        false,
        deferred,
        false,
    )?;
    let mut expanded = vec![];
    for mut item in input {
        match item["type"].as_str().unwrap_or("") {
            "additional_tools" => {
                require(
                    matches!(item["role"].as_str(), Some("system" | "developer")),
                    "additional_tools requires developer or system role",
                )?;
                declarations(
                    &item["tools"],
                    &mut defs,
                    &mut req.identities,
                    true,
                    deferred,
                    false,
                )?;
            }
            "tool_search_call" => {
                require(
                    item["execution"] == "client",
                    "Only client tool search supported",
                )?;
                item["type"] = "function_call".into();
                item["name"] = SEARCH.into();
                if !item["arguments"].is_string() {
                    item["arguments"] = item["arguments"].to_string().into();
                }
            }
            "tool_search_output" => {
                require(
                    item["execution"] == "client" && item["status"] == "completed",
                    "Invalid tool search output",
                )?;
                mark_found(&mut item["tools"], &deferred_names, false);
                declarations(
                    &item["tools"],
                    &mut defs,
                    &mut req.identities,
                    true,
                    deferred,
                    true,
                )?;
                item["type"] = "function_call_output".into();
                item["output"] = json!({"loaded_tools":item["tools"]}).to_string().into();
            }
            _ => {}
        }
        if item["role"] == "developer"
            && let Ok(s) = text(&item["content"], "content")
        {
            let ns = "The following namespaces are no longer available. Do not call tools in them unless those tools are declared in a later update:";
            let tool = "The following tools are no longer available. Do not call them:";
            let mut removed = vec![];
            let mut valid = true;
            for section in s.trim().split("\n\n") {
                let mut lines = section.lines();
                let header = lines.next().unwrap_or("");
                if header != ns && header != tool {
                    valid = false;
                    break;
                }
                for line in lines {
                    if let Some(name) = line.strip_prefix("- ") {
                        removed.push((header == ns, name.to_string()));
                    } else {
                        valid = false;
                    }
                }
            }
            if valid {
                defs.retain(|a, _| {
                    let id = &req.identities[a];
                    let full = id["namespace"]
                        .as_str()
                        .map(|n| format!("{n}.{}", id["name"].as_str().unwrap_or("")))
                        .unwrap_or(id["name"].as_str().unwrap_or("").into());
                    !removed.iter().any(|(ns, n)| {
                        if *ns {
                            id["namespace"] == n.as_str()
                        } else {
                            full == *n
                        }
                    })
                });
            }
        }
        expanded.push(item);
    }
    let mut chat_tools = vec![];
    for (a, t) in &defs {
        let mut f = json!({});
        copy_fields(t, &mut f, &["name", "description", "parameters", "strict"]);
        if t["type"] == "custom" {
            req.custom.insert(a.clone());
            let mut description = t["description"].as_str().unwrap_or("").to_string();
            if t["format"]["type"] == "grammar" {
                require(
                    matches!(t["format"]["syntax"].as_str(), Some("lark" | "regex")),
                    "Unsupported custom grammar",
                )?;
                description += &format!(
                    "\n\nThe input string must follow this {} grammar:\n{}",
                    string(&t["format"], "syntax")?,
                    string(&t["format"], "definition")?
                );
            }
            f["description"] = description.into();
            f["parameters"] = json!({"type":"object","properties":{"input":{"type":"string"}},"required":["input"],"additionalProperties":false});
        }
        require(
            f["parameters"].is_null() || f["parameters"].is_object(),
            "Tool parameters must be an object",
        )?;
        chat_tools.push(json!({"type":"function","function":f}));
    }
    req.selected = defs.keys().cloned().collect();
    let choice = raw.get("tool_choice").cloned().unwrap_or(json!("auto"));
    let resolve = |r: &Value| -> Result<HashSet<String>> {
        let names: HashSet<String> = match r["type"].as_str() {
            Some("namespace") => req
                .identities
                .iter()
                .filter(|(a, v)| defs.contains_key(*a) && v["namespace"] == r["name"])
                .map(|(a, _)| a.clone())
                .collect(),
            Some("local_shell") => [SHELL.into()].into(),
            Some("tool_search") => [SEARCH.into()].into(),
            Some("function" | "custom") => [reference(r, &req.identities)?].into(),
            _ => return Err(Error::bad("Unsupported tool_choice")),
        };
        require(
            !names.is_empty() && names.iter().all(|n| defs.contains_key(n)),
            "tool_choice references unavailable tool",
        )?;
        Ok(names)
    };
    if choice["type"] == "allowed_tools" {
        let mode = string(&choice, "mode")?;
        require(
            matches!(mode, "auto" | "required"),
            "Invalid allowed_tools mode",
        )?;
        let mut selected = HashSet::new();
        for r in array(&choice["tools"], "allowed_tools")? {
            selected.extend(resolve(r)?);
        }
        require(
            !selected.is_empty(),
            "allowed_tools requires nonempty tools",
        )?;
        chat_tools.retain(|t| selected.contains(t["function"]["name"].as_str().unwrap_or("")));
        req.selected = selected;
        req.body["tool_choice"] = mode.into();
    } else if choice.is_object() {
        let selected = resolve(&choice)?;
        require(
            selected.len() == 1 && choice["type"] != "namespace",
            "Use allowed_tools for namespaces",
        )?;
        req.body["tool_choice"] =
            json!({"type":"function","function":{"name":selected.iter().next().unwrap()}});
        req.selected = selected;
    } else {
        require(
            matches!(choice.as_str(), Some("auto" | "none" | "required")),
            "Invalid tool_choice",
        )?;
        require(
            choice != "required" || !defs.is_empty(),
            "Required tool_choice needs tools",
        )?;
        if choice == "none" {
            req.selected.clear();
        }
        req.body["tool_choice"] = choice;
    }
    if !chat_tools.is_empty() {
        req.body["tools"] = chat_tools.into();
    }
    let mut messages = vec![];
    if raw["instructions"].as_str().is_some_and(|s| !s.is_empty()) {
        messages
            .push(json!({"role":"system","content":text(&raw["instructions"],"instructions")?}));
    }
    let mut pending = HashSet::new();
    let mut seen = HashSet::new();
    let mut images = vec![];
    for item in expanded {
        let kind = item["type"].as_str().unwrap_or("message");
        if matches!(kind, "additional_tools" | "configuration_update") {
            continue;
        }
        require(
            kind == "reasoning" || item["encrypted_content"].is_null(),
            "Encrypted input items unsupported",
        )?;
        if !matches!(kind, "function_call_output" | "custom_tool_call_output") && !images.is_empty()
        {
            require(
                pending.is_empty(),
                "All parallel tool results must precede next message",
            )?;
            messages.push(json!({"role":"user","content":std::mem::take(&mut images)}));
        }
        match kind {
            "message" => {
                require(
                    pending.is_empty() || item["role"] == "assistant",
                    "Missing tool results",
                )?;
                require(
                    item["phase"].is_null()
                        || matches!(
                            item["phase"].as_str(),
                            Some("commentary" | "partial_answer" | "final_answer")
                        ),
                    "Invalid message phase",
                )?;
                require(
                    item["phase"].is_null() || item["role"] == "assistant",
                    "Only assistant messages can have phase",
                )?;
                let mut m = json!({"role":item["role"],"content":content(&item["content"],false)?});
                copy_fields(&item, &mut m, &["phase"]);
                messages.push(m);
            }
            "reasoning" => {
                if let Some(carrier) = item["encrypted_content"].as_str() {
                    let s = carrier.strip_prefix(CARRIER).ok_or_else(|| {
                        Error::bad("Only gateway-issued reasoning carriers can be replayed")
                    })?;
                    let d: Value = serde_json::from_str(s)?;
                    require(
                        d["model"] == model
                            && d["thinking"]["content"].is_string()
                            && d["thinking"]["signature"]
                                .as_str()
                                .is_some_and(|s| !s.is_empty()),
                        "Invalid reasoning carrier",
                    )?;
                    messages
                        .push(json!({"role":"assistant","content":null,"thinking":d["thinking"]}));
                } else {
                    let blocks = item
                        .get("content")
                        .filter(|v| !v.is_null() && v.as_array().is_none_or(|a| !a.is_empty()))
                        .or_else(|| item.get("summary").filter(|v| !v.is_null()))
                        .cloned()
                        .unwrap_or(json!([]));
                    let mut s = String::new();
                    for b in array(&blocks, "reasoning content")? {
                        require(
                            matches!(b["type"].as_str(), Some("reasoning_text" | "summary_text")),
                            "Invalid reasoning block",
                        )?;
                        s += string(b, "text")?;
                    }
                    if !s.is_empty() {
                        messages
                            .push(json!({"role":"assistant","content":null,"reasoning_content":s}));
                    }
                }
            }
            "function_call" | "custom_tool_call" => {
                let id = string(&item, "call_id")?;
                require(
                    !id.is_empty() && seen.insert(id.to_string()),
                    "Missing or duplicate call_id",
                )?;
                pending.insert(id.to_string());
                let args = if kind == "custom_tool_call" {
                    json!({"input":string(&item,"input")?}).to_string()
                } else {
                    string(&item, "arguments")?.into()
                };
                messages.push(json!({"role":"assistant","content":null,"tool_calls":[{"id":id,"type":"function","function":{"name":reference(&item,&req.identities)?,"arguments":args}}]}));
            }
            "function_call_output" | "custom_tool_call_output" => {
                let id = string(&item, "call_id")?;
                require(pending.remove(id), "Tool output requires matching call_id")?;
                let result = content(&item["output"], false)?;
                let s = if let Some(parts) = result.as_array() {
                    let mut s = String::new();
                    for p in parts {
                        if p["type"] == "image_url" {
                            images.push(json!({"type":"text","text":format!("Images from tool result {id}")}));
                            images.push(p.clone());
                        } else {
                            s += p["text"].as_str().unwrap_or("");
                        }
                    }
                    s
                } else {
                    result.as_str().unwrap_or("").into()
                };
                messages.push(json!({"role":"tool","tool_call_id":id,"content":s}));
            }
            _ => {
                return Err(Error::bad(format!(
                    "Unsupported Responses input item: {kind}"
                )));
            }
        }
    }
    require(pending.is_empty(), "Missing tool results in history")?;
    if !images.is_empty() {
        messages.push(json!({"role":"user","content":images}));
    }
    let mut merged: Vec<Value> = vec![];
    for mut m in messages {
        require(
            matches!(
                m["role"].as_str(),
                Some("system" | "developer" | "user" | "assistant" | "tool")
            ),
            "Invalid message role",
        )?;
        if m["role"] == "developer" {
            m["role"] = "system".into();
        }
        if let Some(p) = merged.last_mut().filter(|p| {
            p["role"] == "assistant"
                && m["role"] == "assistant"
                && (p["phase"].is_null() || m["phase"].is_null() || p["phase"] == m["phase"])
                && !(m.get("thinking").is_some()
                    && (p.get("thinking").is_some() || p.get("reasoning_content").is_some()))
                && !(m.get("reasoning_content").is_some() && p.get("thinking").is_some())
        }) {
            for k in ["phase", "thinking"] {
                if let Some(v) = m.get(k) {
                    p[k] = v.clone();
                }
            }
            for k in ["content", "reasoning_content"] {
                if let Some(s) = m[k].as_str() {
                    require(
                        !p[k].is_array(),
                        "Adjacent multimodal assistant messages unsupported",
                    )?;
                    p[k] = format!("{}{s}", p[k].as_str().unwrap_or("")).into();
                }
            }
            if let Some(calls) = m["tool_calls"].as_array() {
                if p["tool_calls"].is_null() {
                    p["tool_calls"] = json!([]);
                }
                p["tool_calls"]
                    .as_array_mut()
                    .unwrap()
                    .extend(calls.clone());
            }
        } else {
            merged.push(m);
        }
    }
    require(!merged.is_empty(), "At least one message is required")?;
    req.body["messages"] = merged.into();
    Ok(req)
}
fn messages(raw: &Value, req: &mut Request) -> Result<()> {
    for key in ["container", "mcp_servers", "compaction"] {
        require(
            raw[key].is_null(),
            format!("{key} requires unsupported server runtime"),
        )?;
    }
    let thinking = raw
        .get("thinking")
        .filter(|v| !v.is_null())
        .cloned()
        .unwrap_or(json!({"type":"disabled"}));
    require(
        matches!(
            thinking["type"].as_str(),
            Some("enabled" | "disabled" | "adaptive")
        ),
        "Invalid thinking configuration",
    )?;
    if let Some(o) = thinking.as_object() {
        for k in o.keys() {
            require(
                ["type", "display", "budget_tokens"].contains(&k.as_str()),
                "Unsupported thinking field",
            )?;
        }
    }
    require(
        thinking["display"].is_null()
            || matches!(
                thinking["display"].as_str(),
                Some("omitted" | "summarized" | "updates")
            ),
        "Unsupported thinking.display",
    )?;
    require(
        thinking["display"].is_null() || thinking["type"] != "disabled",
        "thinking.display requires enabled thinking",
    )?;
    if !thinking["budget_tokens"].is_null() {
        require(
            thinking["type"] == "enabled"
                && thinking["budget_tokens"].as_u64().is_some_and(|v| v > 0),
            "Invalid thinking budget",
        )?;
    }
    req.omit_thinking = thinking["display"] == "omitted";
    req.body["enable_thinking"] = (thinking["type"] != "disabled").into();
    copy_fields(
        raw,
        &mut req.body,
        &["temperature", "top_p", "top_k", "max_tokens"],
    );
    if !req.body["max_tokens"].is_null() {
        require(
            req.body["max_tokens"].as_u64().is_some_and(|v| v > 0),
            "max_tokens must be positive",
        )?;
    }
    if let Some(s) = raw.get("stop_sequences") {
        require(
            s.as_array().is_some_and(|a| a.iter().all(Value::is_string)),
            "stop_sequences must be a string array",
        )?;
        req.body["stop"] = s.clone();
    }
    let cfg = &raw["output_config"];
    require(
        cfg.is_null()
            || cfg
                .as_object()
                .is_some_and(|o| o.keys().all(|k| matches!(k.as_str(), "effort" | "format"))),
        "Invalid output_config",
    )?;
    require(
        cfg["effort"].is_null() || cfg["effort"].is_string(),
        "Invalid output_config.effort",
    )?;
    if let Some(e) = cfg["effort"].as_str() {
        require(
            matches!(e, "low" | "medium" | "high" | "xhigh" | "max"),
            "Invalid output_config.effort",
        )?;
        req.body["reasoning_effort"] = e.into();
    }
    require(
        raw["output_format"].is_null() || cfg["format"].is_null(),
        "Use output_format or output_config.format, not both",
    )?;
    let fmt = raw.get("output_format").or(cfg.get("format"));
    if let Some(f) = fmt {
        require(
            f["type"] == "json_schema" && f["schema"].is_object(),
            "Structured output requires JSON schema",
        )?;
        req.body["response_format"] = json!({"type":"json_schema","json_schema":{"name":"codeagent_output","strict":true,"schema":f["schema"]}});
    }
    let tools = raw.get("tools").cloned().unwrap_or(json!([]));
    let mut converted = vec![];
    for t in array(&tools, "tools")? {
        let name = string(t, "name")?;
        require(
            !name.is_empty() && req.selected.insert(name.into()),
            "Tool names must be nonempty and unique",
        )?;
        require(
            t.get("type").is_none_or(|v| v == "custom") && t["input_schema"].is_object(),
            "Only custom function tools are supported",
        )?;
        require(
            t["allowed_callers"].is_null()
                || t["allowed_callers"]
                    .as_array()
                    .is_some_and(|a| !a.is_empty() && a.iter().all(|v| v == "direct")),
            "Only direct tool callers are supported",
        )?;
        let mut f = json!({"name":name,"parameters":t["input_schema"]});
        copy_fields(t, &mut f, &["description", "strict"]);
        if let Some(ex) = t["input_examples"].as_array().filter(|a| !a.is_empty()) {
            f["description"] = format!(
                "{}\nExample inputs:\n{}",
                f["description"].as_str().unwrap_or(""),
                json!(ex)
            )
            .into();
        }
        converted.push(json!({"type":"function","function":f}));
    }
    if !converted.is_empty() {
        req.body["tools"] = converted.into();
    }
    if !raw["tool_choice"].is_null() {
        let c = &raw["tool_choice"];
        let k = string(c, "type")?;
        req.body["tool_choice"] = match k {
            "auto" | "none" => k.into(),
            "any" => "required".into(),
            "tool" => {
                let n = string(c, "name")?;
                require(req.selected.contains(n), "Unknown tool_choice")?;
                json!({"type":"function","function":{"name":n}})
            }
            _ => return Err(Error::bad("Invalid tool_choice")),
        };
        if let Some(b) = c["disable_parallel_tool_use"].as_bool() {
            req.body["parallel_tool_calls"] = (!b).into();
        }
        if k == "none" {
            req.selected.clear();
        }
    }
    let mut out = vec![];
    if !raw["system"].is_null() {
        let s = text(&raw["system"], "system")?;
        if !s.is_empty() {
            out.push(json!({"role":"system","content":s}));
        }
    }
    let mut pending = HashSet::new();
    let mut used = HashSet::new();
    let ms = array(&raw["messages"], "messages")?;
    require(!ms.is_empty(), "messages must be nonempty")?;
    for (i, m) in ms.iter().enumerate() {
        let role = string(m, "role")?;
        require(
            matches!(role, "user" | "assistant" | "system" | "developer"),
            "Invalid message role",
        )?;
        let c = &m["content"];
        if matches!(role, "system" | "developer") {
            let s = text(c, &format!("messages[{i}].content"))?;
            if !s.is_empty() {
                require(
                    pending.is_empty(),
                    "Instructions cannot interrupt tool results",
                )?;
                out.push(json!({"role":"system","content":s}));
            }
            continue;
        }
        if c.is_string() {
            require(pending.is_empty(), "Missing tool_result")?;
            out.push(json!({"role":role,"content":c}));
            continue;
        }
        let mut parts = vec![];
        let mut calls = vec![];
        let mut images = vec![];
        let mut thoughts = String::new();
        let mut signed = vec![];
        let mut seen_text = false;
        for (j, b) in array(c, "content")?.iter().enumerate() {
            match b["type"].as_str().unwrap_or("") {
                "thinking" => {
                    require(role == "assistant", "Thinking requires assistant")?;
                    let t = string(b, "thinking")?;
                    let signature = string(b, "signature")?;
                    if signature.is_empty() {
                        thoughts += t;
                    } else {
                        signed.push(json!({"content":t,"signature":signature}));
                    }
                }
                "tool_use" => {
                    let id = string(b, "id")?;
                    let name = string(b, "name")?;
                    require(
                        role == "assistant"
                            && !id.is_empty()
                            && used.insert(id.to_string())
                            && !name.is_empty()
                            && b["input"].is_object(),
                        "Invalid tool_use",
                    )?;
                    calls.push(json!({"id":id,"type":"function","function":{"name":name,"arguments":b["input"].to_string()}}));
                }
                "tool_result" => {
                    let id = string(b, "tool_use_id")?;
                    require(
                        role == "user" && !seen_text && pending.remove(id),
                        "tool_result must precede text and match pending tool_use",
                    )?;
                    let result = content(b.get("content").unwrap_or(&json!("")), true)?;
                    let mut s = result.as_str().unwrap_or("").to_string();
                    if let Some(p) = result.as_array() {
                        for v in p {
                            if v["type"] == "text" {
                                s += v["text"].as_str().unwrap_or("");
                            }
                        }
                        images.push(json!({"type":"text","text":format!("Tool result with images, tool_use_id={id}")}));
                        images.extend(p.clone());
                        s += &format!(
                            "\n[Images attached in the following user message for tool_use_id={id}]"
                        );
                    }
                    if b["is_error"] == true {
                        s = format!("Tool error: {s}");
                    }
                    out.push(json!({"role":"tool","tool_call_id":id,"content":s}));
                }
                _ => {
                    if role == "assistant" {
                        parts.push(json!({"type":"text","text":text(&json!([b]),&format!("messages[{i}].content[{j}]"))?}));
                    } else {
                        let p = content(&json!([b]), true)?;
                        if let Some(a) = p.as_array() {
                            parts.extend(a.clone());
                        } else {
                            parts.push(json!({"type":"text","text":p}));
                        }
                    }
                    seen_text = true;
                }
            }
        }
        require(pending.is_empty(), "Missing tool_result")?;
        if !images.is_empty() {
            out.push(json!({"role":"user","content":images}));
        }
        if !parts.is_empty() || !calls.is_empty() || !thoughts.is_empty() || !signed.is_empty() {
            let c = if parts.is_empty() {
                Value::Null
            } else if parts.iter().all(|p| p["type"] == "text") {
                parts
                    .iter()
                    .filter_map(|p| p["text"].as_str())
                    .collect::<String>()
                    .into()
            } else {
                parts.into()
            };
            let mut m = json!({"role":role,"content":c});
            if !signed.is_empty() {
                require(
                    signed.len() == 1 && thoughts.is_empty(),
                    "Multiple or mixed signed thinking unsupported",
                )?;
                m["thinking"] = signed.remove(0);
            }
            if !thoughts.is_empty() {
                m["reasoning_content"] = thoughts.into();
            }
            if !calls.is_empty() {
                pending.extend(
                    calls
                        .iter()
                        .filter_map(|c| c["id"].as_str().map(str::to_string)),
                );
                m["tool_calls"] = calls.into();
            }
            out.push(m);
        }
    }
    require(pending.is_empty(), "Missing tool_result")?;
    req.body["messages"] = out.into();
    Ok(())
}

fn mark_found(batch: &mut Value, deferred: &HashSet<String>, nested: bool) {
    if let Some(a) = batch.as_array_mut() {
        for tool in a {
            if tool["type"] == "namespace" {
                mark_found(&mut tool["tools"], deferred, true);
            } else {
                tool["_loaded_deferred"] = (!nested
                    && (tool["defer_loading"] == true
                        || tool["name"].as_str().is_some_and(|n| deferred.contains(n))))
                .into();
            }
        }
    }
}
