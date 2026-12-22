use crate::error::{Error, Result};
use futures_util::{Stream, StreamExt};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, HashSet},
    pin::Pin,
};
pub type Chunks = Pin<Box<dyn Stream<Item = Result<Value>> + Send>>;
pub fn chunks(response: reqwest::Response, require_done: bool) -> Chunks {
    Box::pin(async_stream::try_stream! {
    if !response.headers().get("content-type").and_then(|s|s.to_str().ok()).unwrap_or("").to_lowercase().contains("text/event-stream"){
    let data=crate::backend::bounded(response,32*1024*1024).await?;let value:Value=serde_json::from_slice(&data).map_err(|_|Error::upstream("Upstream did not return JSON"))?;yield value;
    }else{
    let mut stream=response.bytes_stream();let mut buffer=vec![];let mut lines=vec![];let mut event_size=0;let mut done=false;
    while let Some(bytes)=stream.next().await{buffer.extend_from_slice(&bytes?);while let Some(end)=buffer.iter().position(|b|*b==b'\n'){
    if end>1024*1024{Err(Error::upstream("Upstream SSE line too large"))?;}
    let line=String::from_utf8(buffer.drain(..=end).collect()).map_err(|_|Error::upstream("Invalid SSE UTF-8"))?;let line=line.trim_end_matches(['\r','\n']);
    if line.is_empty(){if !lines.is_empty(){let data=lines.join("\n");lines.clear();event_size=0;if data=="[DONE]"{done=true;break}yield serde_json::from_str(&data).map_err(|_|Error::upstream("Malformed upstream SSE JSON"))?;}}
    else if let Some(data)=line.strip_prefix("data:"){event_size+=data.len();if event_size>2*1024*1024{Err(Error::upstream("Upstream SSE event too large"))?;}lines.push(data.trim_start_matches(' ').to_string());}}
    if done{break}
    if buffer.len()>1024*1024{Err(Error::upstream("Upstream SSE line too large"))?;}}
    if !done{if !buffer.is_empty(){let line=String::from_utf8(buffer).map_err(|_|Error::upstream("Invalid SSE UTF-8"))?;if let Some(data)=line.trim_end_matches('\r').strip_prefix("data:"){lines.push(data.trim_start_matches(' ').to_string());}}
    if !lines.is_empty(){let data=lines.join("\n");if data=="[DONE]"{done=true}else{yield serde_json::from_str(&data).map_err(|_|Error::upstream("Malformed upstream SSE JSON"))?;}}
    if require_done&&!done{Err(Error::new(502,"incomplete_upstream_stream","Upstream SSE ended without [DONE]"))?;}}
    }
    })
}
pub fn merge(target: &mut Value, delta: &Value) -> Result<()> {
    if !target.is_object() {
        *target = json!({})
    }
    let o = delta
        .as_object()
        .ok_or_else(|| Error::upstream("Invalid delta"))?;
    for (k, v) in o {
        if v.is_null() {
            if target.get(k).is_none() {
                target[k] = Value::Null;
            }
        } else if k == "tool_calls" {
            if target[k].is_null() {
                target[k] = json!([]);
            }
            for c in v
                .as_array()
                .ok_or_else(|| Error::upstream("Invalid tool_calls"))?
            {
                let i = c["index"].as_u64().unwrap_or(0) as usize;
                if i > 1024 {
                    return Err(Error::upstream("Invalid tool index"));
                }
                let a = target[k].as_array_mut().unwrap();
                while a.len() <= i {
                    a.push(json!({}));
                }
                let mut d = c.clone();
                d.as_object_mut().unwrap().remove("index");
                merge(&mut a[i], &d)?;
            }
        } else if v.is_object() {
            merge(&mut target[k], v)?;
        } else if let Some(a) = v.as_array() {
            if !target[k].is_array() {
                target[k] = json!([]);
            }
            target[k].as_array_mut().unwrap().extend(a.clone());
        } else if let Some(s) = v
            .as_str()
            .filter(|_| !matches!(k.as_str(), "role" | "id" | "type"))
        {
            target[k] = format!("{}{s}", target[k].as_str().unwrap_or("")).into();
        } else {
            target[k] = v.clone();
        }
    }
    Ok(())
}
pub struct Chat {
    expected: usize,
    finished: HashSet<usize>,
    seen: HashSet<usize>,
    total: usize,
    result: Value,
    choices: BTreeMap<usize, Value>,
    pub include_usage: bool,
}
impl Chat {
    pub fn new(expected: usize, include_usage: bool) -> Self {
        Self {
            expected,
            finished: HashSet::new(),
            seen: HashSet::new(),
            total: 0,
            result: json!({}),
            choices: BTreeMap::new(),
            include_usage,
        }
    }
    pub fn chunk(&mut self, value: Value) -> Result<Vec<Value>> {
        if !value.is_object() || !value["error"].is_null() || value["success"] == false {
            return Err(Error::upstream("Upstream returned an error response"));
        }
        self.total += serde_json::to_vec(&value)?.len();
        if self.total > 32 * 1024 * 1024 {
            return Err(Error::upstream("Upstream response too large"));
        }
        let choices = value["choices"]
            .as_array()
            .ok_or_else(|| Error::upstream("Missing choices"))?;
        if choices.first().is_some_and(|c| c.get("message").is_some()) {
            let mut base = value.clone();
            base.as_object_mut().unwrap().remove("choices");
            base.as_object_mut().unwrap().remove("usage");
            base["object"] = "chat.completion.chunk".into();
            let mut events = vec![];
            for c in choices {
                let mut delta = c["message"].clone();
                if let Some(calls) = delta["tool_calls"].as_array_mut() {
                    for (i, call) in calls.iter_mut().enumerate() {
                        call["index"] = i.into();
                    }
                }
                let mut event = base.clone();
                event["choices"] = json!([{"index":c.get("index").cloned().unwrap_or(json!(0)),"delta":delta,"finish_reason":null}]);
                events.extend(self.chunk(event)?);
                let mut finish = base.clone();
                finish["choices"] = json!([{"index":c.get("index").cloned().unwrap_or(json!(0)),"delta":{},"finish_reason":c["finish_reason"],"logprobs":c["logprobs"]}]);
                events.extend(self.chunk(finish)?);
            }
            if !value["usage"].is_null() {
                let mut usage = base;
                usage["choices"] = json!([]);
                usage["usage"] = value["usage"].clone();
                let last = self.chunk(usage)?;
                if self.include_usage {
                    events.extend(last);
                }
            }
            return Ok(events);
        }
        for (k, v) in value.as_object().unwrap() {
            if k != "choices" && k != "object" && !v.is_null() {
                self.result[k] = v.clone();
            }
        }
        for c in choices {
            let i = c["index"].as_u64().unwrap_or(0) as usize;
            if i >= self.expected || self.finished.contains(&i) || !c["delta"].is_object() {
                return Err(Error::upstream(
                    "Invalid or completed choice index, or missing delta",
                ));
            }
            self.seen.insert(i);
            if !c["finish_reason"].is_null() {
                self.finished.insert(i);
            }
            let output=self.choices.entry(i).or_insert(json!({"index":i,"message":{"role":"assistant","content":null},"finish_reason":null}));
            merge(&mut output["message"], &c["delta"])?;
            for (k, v) in c.as_object().unwrap() {
                if k != "delta" && k != "index" {
                    if k == "logprobs" && v.is_object() {
                        merge(&mut output[k], v)?;
                    } else {
                        output[k] = v.clone();
                    }
                }
            }
        }
        Ok(vec![value])
    }
    pub fn finish(&mut self) -> Result<Value> {
        if self.seen.len() != self.expected || self.finished != self.seen {
            return Err(Error::new(
                502,
                "incomplete_upstream_stream",
                "Upstream stream ended before all choices finished",
            ));
        }
        self.result["object"] = "chat.completion".into();
        self.result["choices"] = self.choices.values().cloned().collect::<Vec<_>>().into();
        Ok(self.result.clone())
    }
}
