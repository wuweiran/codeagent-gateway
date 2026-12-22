use crate::{
    error::{Error, Result, now, uid},
    protocol::{CARRIER, Request, SEARCH, SHELL},
};
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashSet};
pub type Event = (Option<String>, Value);
fn bad(s: impl Into<String>) -> Error {
    Error::new(502, "upstream_protocol_error", s)
}
#[derive(Default)]
struct Call {
    id: String,
    name: String,
    args: String,
    parts: Vec<String>,
    sent_parts: usize,
    index: Option<usize>,
    sent: usize,
}
pub struct Output {
    pub req: Request,
    id: String,
    created: u64,
    sequence: u64,
    items: Vec<Value>,
    slots: BTreeMap<String, usize>,
    calls: BTreeMap<usize, Call>,
    usage: Value,
    finish: Option<String>,
    phase: Option<String>,
    signature: String,
    unsigned: bool,
    active: Option<usize>,
    deferred: Vec<(String, String)>,
    size: usize,
    pub result: Option<Value>,
}
impl Output {
    pub fn new(req: Request) -> Self {
        let id = uid(if req.protocol == "messages" {
            "msg_"
        } else {
            "resp_"
        });
        Self {
            req,
            id,
            created: now() as u64,
            sequence: 0,
            items: vec![],
            slots: BTreeMap::new(),
            calls: BTreeMap::new(),
            usage: json!({}),
            finish: None,
            phase: None,
            signature: String::new(),
            unsigned: false,
            active: None,
            deferred: vec![],
            size: 0,
            result: None,
        }
    }
    fn event(&mut self, kind: &str, mut fields: Value) -> Event {
        fields["type"] = kind.into();
        if self.req.protocol == "responses" {
            fields["sequence_number"] = self.sequence.into();
            self.sequence += 1;
        }
        (Some(kind.into()), fields)
    }
    fn usage(&self) -> Result<Value> {
        let input = self.usage["prompt_tokens"].as_u64().unwrap_or(0);
        let output = self.usage["completion_tokens"].as_u64().unwrap_or(0);
        if self.req.protocol == "messages" {
            let cached = self.usage["prompt_tokens_details"]["cached_tokens"].as_u64();
            if cached.is_some_and(|c| c > input) {
                return Err(bad("Cached tokens exceed total prompt tokens"));
            }
            let mut u = json!({"input_tokens":input-cached.unwrap_or(0),"output_tokens":output});
            if let Some(c) = cached {
                u["cache_read_input_tokens"] = c.into();
            }
            Ok(u)
        } else {
            if self.usage.as_object().is_none_or(|o| o.is_empty()) {
                return Ok(Value::Null);
            }
            let mut u =
                json!({"input_tokens":input,"output_tokens":output,"total_tokens":input+output});
            for (src, dst, k) in [
                (
                    "prompt_tokens_details",
                    "input_tokens_details",
                    "cached_tokens",
                ),
                (
                    "completion_tokens_details",
                    "output_tokens_details",
                    "reasoning_tokens",
                ),
            ] {
                if let Some(n) = self.usage[src][k].as_u64() {
                    u[dst] = json!({k:n});
                }
            }
            Ok(u)
        }
    }
    fn response(&self, status: &str) -> Result<Value> {
        if self.req.protocol == "messages" {
            let mut m = json!({"id":self.id,"type":"message","role":"assistant","model":self.req.model,"content":if status=="in_progress"{vec![]}else{self.items.clone()},"stop_reason":if status=="in_progress"{Value::Null}else{match self.finish.as_deref(){Some("tool_calls")=>json!("tool_use"),Some("length")=>json!("max_tokens"),_=>json!("end_turn")}},"stop_sequence":null,"usage":self.usage()?});
            if !self.req.edits.is_empty() {
                m["context_management"] = json!({"applied_edits":self.req.edits});
            }
            Ok(m)
        } else {
            let mut m = json!({"id":self.id,"object":"response","created_at":self.created,"model":self.req.model,"status":status,"output":if status=="in_progress"{vec![]}else{self.items.clone()},"error":null,"incomplete_details":if status=="incomplete"{json!({"reason":if self.finish.as_deref()==Some("content_filter"){"content_filter"}else{"max_output_tokens"}})}else{Value::Null},"parallel_tool_calls":self.req.body.get("parallel_tool_calls").cloned().unwrap_or(json!(true)),"usage":if status=="in_progress"{Value::Null}else{self.usage()?},"store":false});
            m.as_object_mut()
                .unwrap()
                .extend(self.req.options.as_object().unwrap().clone());
            Ok(m)
        }
    }
    pub fn start(&mut self) -> Result<Vec<Event>> {
        let r = self.response("in_progress")?;
        Ok(if self.req.protocol == "messages" {
            vec![self.event("message_start", json!({"message":r}))]
        } else {
            vec![
                self.event("response.created", json!({"response":r})),
                self.event("response.in_progress", json!({"response":r})),
            ]
        })
    }
    fn close(&mut self, out: &mut Vec<Event>) {
        if let Some(i) = self.active.take() {
            if self.items[i]["type"] == "thinking" {
                out.push(self.event("content_block_delta",json!({"index":i,"delta":{"type":"signature_delta","signature":self.items[i]["signature"]}})));
            }
            out.push(self.event("content_block_stop", json!({"index":i})));
        }
    }
    fn text(&mut self, kind: &str, text: &str, out: &mut Vec<Event>) -> Result<()> {
        if text.is_empty() {
            return Ok(());
        }
        if self.req.protocol == "messages" {
            if self
                .active
                .is_some_and(|i| self.items[i]["type"] == "tool_use")
            {
                self.deferred.push((kind.into(), text.into()));
                return Ok(());
            }
            let kind = if kind == "reasoning" {
                "thinking"
            } else {
                kind
            };
            let text = if kind == "thinking" && self.req.omit_thinking {
                ""
            } else {
                text
            };
            if self.active.is_none_or(|i| self.items[i]["type"] != kind) {
                self.close(out);
                let i = self.items.len();
                let mut item = json!({"type":kind,kind:""});
                if kind == "thinking" {
                    item["signature"] = "".into();
                }
                self.items.push(item.clone());
                self.active = Some(i);
                out.push(self.event(
                    "content_block_start",
                    json!({"index":i,"content_block":item}),
                ));
            }
            let i = self.active.unwrap();
            self.items[i][kind] =
                format!("{}{text}", self.items[i][kind].as_str().unwrap_or("")).into();
            out.push(self.event("content_block_delta",json!({"index":i,"delta":{"type":if kind=="thinking"{"thinking_delta"}else{"text_delta"},kind:text}})));
            return Ok(());
        }
        let reasoning = kind == "reasoning";
        let refusal = kind == "refusal";
        let slot = if reasoning {
            "reasoning".to_string()
        } else {
            format!("{kind}:{:?}", self.phase)
        };
        let key = if reasoning { "summary" } else { "content" };
        let field = if refusal { "refusal" } else { "text" };
        let i = if let Some(i) = self.slots.get(&slot) {
            *i
        } else {
            let i = self.items.len();
            self.slots.insert(slot, i);
            let mut item = if reasoning {
                json!({"id":uid("rs_"),"type":"reasoning","summary":[],"status":"in_progress"})
            } else {
                json!({"id":uid("msg_"),"type":"message","role":"assistant","content":[],"status":"in_progress"})
            };
            if !reasoning && let Some(p) = &self.phase {
                item["phase"] = p.clone().into();
            }
            out.push(self.event(
                "response.output_item.added",
                json!({"output_index":i,"item":item}),
            ));
            let part = if reasoning {
                json!({"type":"summary_text","text":""})
            } else if refusal {
                json!({"type":"refusal","refusal":""})
            } else {
                json!({"type":"output_text","text":"","annotations":[]})
            };
            item[key] = json!([part]);
            self.items.push(item);
            out.push(self.event(if reasoning{"response.reasoning_summary_part.added"}else{"response.content_part.added"},json!({"item_id":self.items[i]["id"],"output_index":i,if reasoning{"summary_index"}else{"content_index"}:0,"part":part})));
            i
        };
        self.items[i][key][0][field] = format!(
            "{}{text}",
            self.items[i][key][0][field].as_str().unwrap_or("")
        )
        .into();
        out.push(self.event(if reasoning{"response.reasoning_summary_text.delta"}else if refusal{"response.refusal.delta"}else{"response.output_text.delta"},json!({"item_id":self.items[i]["id"],"output_index":i,if reasoning{"summary_index"}else{"content_index"}:0,"delta":text})));
        Ok(())
    }
    fn signature(&mut self, s: &str, out: &mut Vec<Event>) -> Result<()> {
        if self.req.protocol == "responses" {
            self.signature += s;
            return Ok(());
        }
        if self
            .active
            .is_some_and(|i| self.items[i]["type"] == "tool_use")
        {
            self.deferred.push(("signature".into(), s.into()));
            return Ok(());
        }
        if self
            .active
            .is_none_or(|i| self.items[i]["type"] != "thinking")
        {
            self.close(out);
            let i = self.items.len();
            let item = json!({"type":"thinking","thinking":"","signature":""});
            self.items.push(item.clone());
            self.active = Some(i);
            out.push(self.event(
                "content_block_start",
                json!({"index":i,"content_block":item}),
            ));
        }
        let i = self.active.unwrap();
        self.items[i]["signature"] =
            format!("{}{s}", self.items[i]["signature"].as_str().unwrap_or("")).into();
        Ok(())
    }
    fn tool(&mut self, index: usize, out: &mut Vec<Event>) -> Result<()> {
        let mut call = self.calls.remove(&index).unwrap();
        let ready = !call.id.is_empty() && self.req.selected.contains(&call.name);
        if ready {
            if self.req.protocol == "messages" {
                if call.index.is_none()
                    && !call.args.is_empty()
                    && self
                        .active
                        .is_none_or(|i| self.items[i]["type"] != "tool_use")
                {
                    self.close(out);
                    let i = self.items.len();
                    let item = json!({"type":"tool_use","id":call.id,"name":call.name,"input":{}});
                    self.items.push(item.clone());
                    self.active = Some(i);
                    call.index = Some(i);
                    out.push(self.event(
                        "content_block_start",
                        json!({"index":i,"content_block":item}),
                    ));
                }
                if let Some(i) = call.index {
                    for delta in &call.parts[call.sent_parts..] {
                        if !delta.is_empty() {
                            out.push(self.event("content_block_delta",json!({"index":i,"delta":{"type":"input_json_delta","partial_json":delta}})));
                        }
                    }
                    call.sent_parts = call.parts.len();
                }
            } else if !self.req.custom.contains(&call.name)
                && call.name != SHELL
                && call.name != SEARCH
            {
                if call.index.is_none() {
                    let i = self.items.len();
                    let mut item = json!({"id":uid("fc_"),"type":"function_call","call_id":call.id,"arguments":"","status":"in_progress"});
                    item.as_object_mut().unwrap().extend(
                        self.req
                            .identities
                            .get(&call.name)
                            .cloned()
                            .unwrap_or(json!({"name":call.name}))
                            .as_object()
                            .unwrap()
                            .clone(),
                    );
                    self.items.push(item.clone());
                    call.index = Some(i);
                    out.push(self.event(
                        "response.output_item.added",
                        json!({"output_index":i,"item":item}),
                    ));
                }
                let i = call.index.unwrap();
                let delta = &call.args[call.sent..];
                if !delta.is_empty() {
                    self.items[i]["arguments"] = call.args.clone().into();
                    out.push(self.event(
                        "response.function_call_arguments.delta",
                        json!({"item_id":self.items[i]["id"],"output_index":i,"delta":delta}),
                    ));
                    call.sent = call.args.len();
                }
            }
        }
        self.calls.insert(index, call);
        Ok(())
    }
    pub fn chunk(&mut self, chunk: Value) -> Result<Vec<Event>> {
        if !chunk.is_object()
            || !chunk["error"].is_null()
            || chunk["success"] == false
            || chunk["type"] == "error"
        {
            return Err(bad("Upstream returned an error event"));
        }
        self.size += serde_json::to_vec(&chunk)?.len();
        if self.size > 32 * 1024 * 1024 {
            return Err(bad("Upstream output limit exceeded"));
        }
        if let Some(u) = chunk["usage"].as_object() {
            for k in ["prompt_tokens", "completion_tokens"] {
                if let Some(v) = u.get(k)
                    && !v.is_u64()
                {
                    return Err(bad("Invalid upstream token count"));
                }
            }
            self.usage.as_object_mut().unwrap().extend(u.clone());
            self.usage()?;
        }
        let choices = chunk["choices"]
            .as_array()
            .ok_or_else(|| bad("Upstream missing choices"))?;
        let mut out = vec![];
        for choice in choices {
            if choice.get("index").is_some_and(|v| v != 0) {
                return Err(bad("Multiple upstream choices unsupported"));
            }
            let d = choice
                .get("delta")
                .or(choice.get("message"))
                .filter(|v| v.is_object())
                .ok_or_else(|| bad("Upstream missing message/delta"))?;
            if self.finish.is_some() && d.as_object().is_some_and(|o| !o.is_empty()) {
                return Err(bad("Upstream sent content after finish_reason"));
            }
            if let Some(p) = d["phase"].as_str() {
                if !["commentary", "partial_answer", "final_answer"].contains(&p) {
                    return Err(bad("Invalid upstream message phase"));
                }
                if self.phase.as_deref() != Some(p) {
                    self.slots.remove(&format!("text:{:?}", Some(p)));
                    self.slots.remove(&format!("refusal:{:?}", Some(p)));
                    self.phase = Some(p.into());
                }
            }
            let structured = d["thinking"].is_object();
            let reason = if structured {
                d["thinking"]
                    .get("content")
                    .or(d.get("reasoning_content"))
                    .or(d.get("reasoning"))
            } else {
                d.get("reasoning_content").or(d.get("reasoning"))
            };
            if let Some(r) = reason.filter(|v| !v.is_null()) {
                let s = r
                    .as_str()
                    .ok_or_else(|| bad("Upstream reasoning must be string"))?;
                if !s.is_empty() {
                    if self.req.protocol == "messages" && self.req.body["enable_thinking"] != true {
                        return Err(bad("Upstream returned thinking while disabled"));
                    }
                    if !structured {
                        self.unsigned = true;
                    }
                    self.text("reasoning", s, &mut out)?;
                }
            }
            if let Some(s) = d["thinking"].get("signature") {
                self.signature(
                    s.as_str()
                        .ok_or_else(|| bad("Thinking signature must be string"))?,
                    &mut out,
                )?;
            }
            if !self.signature.is_empty() && self.unsigned {
                return Err(bad(
                    "Cannot associate signature with mixed reasoning sources",
                ));
            }
            if let Some(r) = d.get("refusal").filter(|v| !v.is_null()) {
                if self.req.protocol == "messages" {
                    return Err(bad("Unsupported upstream refusal"));
                }
                self.text(
                    "refusal",
                    r.as_str().ok_or_else(|| bad("Refusal must be string"))?,
                    &mut out,
                )?;
            }
            if let Some(t) = d.get("content").filter(|v| !v.is_null()) {
                self.text(
                    "text",
                    t.as_str()
                        .ok_or_else(|| bad("Upstream content must be string"))?,
                    &mut out,
                )?;
            }
            if let Some(calls) = d["tool_calls"].as_array() {
                for (position, c) in calls.iter().enumerate() {
                    if !c.is_object()
                        || (!c["index"].is_null() && c["index"].as_u64().is_none())
                        || (!c["id"].is_null() && !c["id"].is_string())
                        || (!c["function"].is_null() && !c["function"].is_object())
                        || (!c["function"]["name"].is_null() && !c["function"]["name"].is_string())
                        || (!c["function"]["arguments"].is_null()
                            && !c["function"]["arguments"].is_string())
                    {
                        return Err(bad("Invalid streamed tool call fields"));
                    }
                    let index = c["index"].as_u64().unwrap_or(position as u64) as usize;
                    if index >= 1024 {
                        return Err(bad("Invalid tool call index"));
                    }
                    let ident = c["id"].as_str().unwrap_or("");
                    if !ident.is_empty()
                        && self
                            .calls
                            .iter()
                            .any(|(i, call)| *i != index && call.id == ident)
                    {
                        return Err(bad("Duplicate tool call ID"));
                    }
                    let slot = self.calls.entry(index).or_default();
                    if !ident.is_empty() {
                        if !slot.id.is_empty() && slot.id != ident {
                            return Err(bad("Changed tool call ID"));
                        }
                        slot.id = ident.into();
                    }
                    let name = c["function"]["name"].as_str().unwrap_or("");
                    if slot.index.is_some() && !name.is_empty() {
                        return Err(bad("Tool name changed after output started"));
                    }
                    slot.name += name;
                    let args = c["function"]["arguments"].as_str().unwrap_or("");
                    slot.args += args;
                    slot.parts.push(args.to_string());
                    if !(self.req.protocol == "messages" && choice["finish_reason"] == "length") {
                        self.tool(index, &mut out)?;
                    }
                }
            }
            if let Some(r) = choice["finish_reason"].as_str() {
                if self.finish.as_ref().is_some_and(|f| f != r) {
                    return Err(bad("Conflicting finish reasons"));
                }
                self.finish = Some(r.into());
            }
        }
        Ok(out)
    }
    pub fn finish(&mut self) -> Result<Vec<Event>> {
        let reason = self
            .finish
            .clone()
            .ok_or_else(|| bad("Missing upstream finish reason"))?;
        if !["stop", "length", "content_filter", "tool_calls"].contains(&reason.as_str()) {
            return Err(bad("Unsupported upstream finish reason"));
        }
        if self.req.protocol == "messages" && reason == "content_filter" {
            return Err(bad(
                "Unsupported upstream finish reason for Messages: content_filter",
            ));
        }
        let incomplete = matches!(reason.as_str(), "length" | "content_filter");
        if incomplete && self.calls.values().any(|c| c.index.is_some()) {
            return Err(bad(format!(
                "Upstream truncated a streamed tool call; no tool completion was emitted; {}",
                json!({"finish_reason":reason,"output_limits":self.req.body.as_object().unwrap().iter().filter(|(k,_)|matches!(k.as_str(),"max_tokens"|"max_completion_tokens")).map(|(k,v)|(k.clone(),v.clone())).collect::<serde_json::Map<String,Value>>(),"usage":self.usage})
            )));
        }
        if incomplete {
            self.calls.clear();
        }
        let mut parsed = BTreeMap::new();
        let mut ids = HashSet::new();
        for (i, c) in &self.calls {
            if c.id.is_empty() || !ids.insert(c.id.clone()) || !self.req.selected.contains(&c.name)
            {
                return Err(bad("Unknown tool, duplicate or missing call ID"));
            }
            let v: Value =
                serde_json::from_str(&c.args).map_err(|_| bad("Invalid tool argument JSON"))?;
            if !v.is_object() || self.req.custom.contains(&c.name) && !v["input"].is_string() {
                return Err(bad(
                    "Tool arguments must be object; custom input must be string",
                ));
            }
            parsed.insert(*i, v);
        }
        if reason == "tool_calls" && self.calls.is_empty() {
            return Err(bad("Tool finish without calls"));
        }
        let mut out = vec![];
        if self.req.protocol == "messages" {
            if !self.calls.is_empty() && reason != "tool_calls" {
                return Err(bad("Tool calls without tool_calls finish"));
            }
            for (i, c) in &self.calls {
                if let Some(b) = c.index {
                    self.items[b]["input"] = parsed[i].clone();
                }
            }
            self.close(&mut out);
            let keys: Vec<_> = self.calls.keys().copied().collect();
            for i in keys {
                if self.calls[&i].index.is_none() {
                    self.tool(i, &mut out)?;
                    let b = self.calls[&i]
                        .index
                        .ok_or_else(|| bad("Empty tool arguments"))?;
                    self.items[b]["input"] = parsed[&i].clone();
                    self.close(&mut out);
                }
            }
            for (kind, s) in std::mem::take(&mut self.deferred) {
                if kind == "signature" {
                    self.signature(&s, &mut out)?;
                } else {
                    self.text(&kind, &s, &mut out)?;
                }
            }
            self.close(&mut out);
            let response = self.response("completed")?;
            let mut delta = json!({"delta":{"stop_reason":response["stop_reason"],"stop_sequence":null},"usage":response["usage"]});
            if !self.req.edits.is_empty() {
                delta["context_management"] = json!({"applied_edits":self.req.edits});
            }
            out.push(self.event("message_delta", delta));
            out.push(self.event("message_stop", json!({})));
            self.result = Some(response);
            return Ok(out);
        }
        if !self.signature.is_empty() {
            let i = *self
                .slots
                .get("reasoning")
                .ok_or_else(|| bad("Signature without reasoning"))?;
            if !incomplete {
                self.items[i]["encrypted_content"]=format!("{CARRIER}{}",json!({"model":self.req.model,"thinking":{"content":self.items[i]["summary"][0]["text"],"signature":self.signature}})).into();
            }
        }
        let mut buffered = HashSet::new();
        for (i, c) in &self.calls {
            if c.index.is_some() {
                continue;
            }
            let custom = self.req.custom.contains(&c.name);
            let mut item = json!({"id":uid(if custom{"ct_"}else{"fc_"}),"type":if custom{"custom_tool_call"}else{"function_call"},"call_id":c.id,if custom{"input"}else{"arguments"}:if custom{parsed[i]["input"].clone()}else{json!(c.args)},"status":"in_progress"});
            item.as_object_mut().unwrap().extend(
                self.req
                    .identities
                    .get(&c.name)
                    .cloned()
                    .unwrap_or(json!({"name":c.name}))
                    .as_object()
                    .unwrap()
                    .clone(),
            );
            if c.name == SEARCH {
                item = json!({"id":uid("tsc_"),"type":"tool_search_call","call_id":c.id,"execution":"client","arguments":parsed[i],"status":"in_progress"});
            }
            if c.name == SHELL {
                if parsed[i]["type"] != "exec" || !parsed[i]["command"].is_array() {
                    return Err(bad("Invalid local shell action"));
                }
                item = json!({"id":uid("lsh_"),"type":"local_shell_call","call_id":c.id,"action":parsed[i],"status":"in_progress"});
            }
            buffered.insert(self.items.len());
            self.items.push(item);
        }
        for i in 0..self.items.len() {
            let mut item = self.items[i].clone();
            match item["type"].as_str().unwrap_or("") {
                "reasoning" | "message" => {
                    let thinking = item["type"] == "reasoning";
                    let part = item[if thinking { "summary" } else { "content" }][0].clone();
                    let mut fields = json!({"item_id":item["id"],"output_index":i,if thinking{"summary_index"}else{"content_index"}:0});
                    let refusal = part["type"] == "refusal";
                    fields[if refusal { "refusal" } else { "text" }] =
                        part[if refusal { "refusal" } else { "text" }].clone();
                    out.push(self.event(
                        if thinking {
                            "response.reasoning_summary_text.done"
                        } else if refusal {
                            "response.refusal.done"
                        } else {
                            "response.output_text.done"
                        },
                        fields.clone(),
                    ));
                    fields.as_object_mut().unwrap().remove(if refusal {
                        "refusal"
                    } else {
                        "text"
                    });
                    fields["part"] = part;
                    out.push(self.event(
                        if thinking {
                            "response.reasoning_summary_part.done"
                        } else {
                            "response.content_part.done"
                        },
                        fields,
                    ));
                    item["status"] = if incomplete {
                        "incomplete"
                    } else {
                        "completed"
                    }
                    .into();
                }
                "tool_search_call" | "local_shell_call" => {
                    out.push(self.event(
                        "response.output_item.added",
                        json!({"output_index":i,"item":item}),
                    ));
                    item["status"] = "completed".into();
                }
                _ => {
                    let custom = item["type"] == "custom_tool_call";
                    let field = if custom { "input" } else { "arguments" };
                    let prefix = if custom {
                        "response.custom_tool_call_input"
                    } else {
                        "response.function_call_arguments"
                    };
                    let fields = json!({"item_id":item["id"],"output_index":i});
                    if buffered.contains(&i) {
                        let mut empty = item.clone();
                        empty[field] = "".into();
                        out.push(self.event(
                            "response.output_item.added",
                            json!({"output_index":i,"item":empty}),
                        ));
                        let mut delta = fields.clone();
                        delta["delta"] = item[field].clone();
                        if custom {
                            delta["call_id"] = item["call_id"].clone();
                        }
                        out.push(self.event(&format!("{prefix}.delta"), delta));
                    }
                    let mut done = fields;
                    done[field] = item[field].clone();
                    if custom {
                        done["call_id"] = item["call_id"].clone();
                    }
                    out.push(self.event(&format!("{prefix}.done"), done));
                    item["status"] = "completed".into();
                }
            }
            self.items[i] = item.clone();
            out.push(self.event(
                "response.output_item.done",
                json!({"output_index":i,"item":item}),
            ));
        }
        let status = if incomplete {
            "incomplete"
        } else {
            "completed"
        };
        let result = self.response(status)?;
        out.push(self.event(&format!("response.{status}"), json!({"response":result})));
        self.result = Some(result);
        Ok(out)
    }
    pub fn failed(&mut self, e: &Error) -> Event {
        if self.req.protocol == "messages" {
            return (Some("error".into()), e.body(true));
        }
        let mut response = self
            .response("failed")
            .unwrap_or(json!({"id":self.id,"status":"failed"}));
        response["output"] = json!([]);
        response["error"] = json!({"code":e.code,"message":e.message});
        self.event("response.failed", json!({"response":response}))
    }
}
