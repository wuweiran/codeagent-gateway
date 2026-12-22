use crate::error::{Error, Result, require};
use serde_json::{Value, json};
use std::collections::{HashMap, HashSet};
const PLACEHOLDER: &str =
    "[Tool result cleared by context management; retrieve it again if needed.]";
fn has_image(v: &Value) -> bool {
    match v {
        Value::Object(o) => {
            matches!(v["type"].as_str(), Some("image" | "image_url")) || o.values().any(has_image)
        }
        Value::Array(a) => a.iter().any(has_image),
        _ => false,
    }
}
fn estimate(v: &Value) -> Result<u64> {
    require(
        !has_image(v),
        "Token-triggered context edits require text-only history",
    )?;
    Ok((serde_json::to_vec(v)?.len() as u64).div_ceil(3))
}
fn number(v: &Value, key: &str, kind: &str, default: u64, min: u64) -> Result<u64> {
    if v[key].is_null() {
        return Ok(default);
    }
    require(
        v[key]["type"] == kind,
        "Invalid context edit threshold type",
    )?;
    v[key]["value"]
        .as_u64()
        .filter(|n| *n >= min)
        .ok_or_else(|| Error::bad("Invalid context edit threshold"))
}
pub fn prepare(raw: &mut Value) -> Result<Vec<Value>> {
    require(
        raw["compaction"].is_null() || raw["compaction"] == false,
        "Server-side compaction unsupported",
    )?;
    let messages = raw["messages"]
        .as_array()
        .ok_or_else(|| Error::bad("messages must be array"))?;
    require(!messages.is_empty(), "messages must be nonempty")?;
    for m in messages {
        if let Some(a) = m["content"].as_array() {
            require(
                !a.iter().any(|b| b["type"] == "compaction"),
                "Compaction blocks unsupported",
            )?;
        }
    }
    let Some(spec) = raw.as_object_mut().unwrap().remove("context_management") else {
        return Ok(vec![]);
    };
    if spec.is_null() {
        return Ok(vec![]);
    }
    let edits = spec["edits"]
        .as_array()
        .ok_or_else(|| Error::bad("Invalid context_management.edits"))?;
    let mut applied = vec![];
    for (index, edit) in edits.iter().enumerate() {
        match edit["type"].as_str() {
            Some("clear_thinking_20251015") => {
                require(index == 0, "clear_thinking must be first edit")?;
                if edit["keep"] == "all" || edit["keep"]["type"] == "all" {
                    continue;
                }
                let count = number(edit, "keep", "thinking_turns", 1, 1)?;
                let mut turn = 0u64;
                let mut turns = vec![];
                for m in raw["messages"].as_array().unwrap() {
                    let only_results = m["content"].as_array().is_some_and(|a| {
                        !a.is_empty() && a.iter().all(|b| b["type"] == "tool_result")
                    });
                    if m["role"] == "user" && !only_results {
                        turn += 1;
                    }
                    turns.push(turn);
                }
                let mut cleared = HashSet::new();
                let mut tokens = 0;
                for (m, t) in raw["messages"]
                    .as_array_mut()
                    .unwrap()
                    .iter_mut()
                    .zip(turns)
                {
                    if m["role"] != "assistant" || t > turn.saturating_sub(count) {
                        continue;
                    }
                    if let Some(parts) = m["content"].as_array_mut() {
                        let mut retained = vec![];
                        for b in std::mem::take(parts) {
                            if matches!(b["type"].as_str(), Some("thinking" | "redacted_thinking"))
                            {
                                tokens += estimate(&b)?;
                                cleared.insert(t);
                            } else {
                                retained.push(b);
                            }
                        }
                        *parts = retained;
                    }
                }
                raw["messages"]
                    .as_array_mut()
                    .unwrap()
                    .retain(|m| !(m["role"] == "assistant" && m["content"] == json!([])));
                if !cleared.is_empty() {
                    applied.push(json!({"type":"clear_thinking_20251015","cleared_thinking_turns":cleared.len(),"cleared_input_tokens":tokens}));
                }
            }
            Some("clear_tool_uses_20250919") => {
                require(
                    edit["clear_tool_inputs"].is_null() || edit["clear_tool_inputs"] == false,
                    "clear_tool_inputs unsupported",
                )?;
                let keep = number(edit, "keep", "tool_uses", 3, 0)? as usize;
                let excluded = edit["exclude_tools"]
                    .as_array()
                    .cloned()
                    .unwrap_or_default();
                let mut uses = HashMap::new();
                let mut results = vec![];
                for (i, m) in raw["messages"].as_array().unwrap().iter().enumerate() {
                    if let Some(a) = m["content"].as_array() {
                        for (j, b) in a.iter().enumerate() {
                            if b["type"] == "tool_use" {
                                uses.insert(
                                    b["id"].as_str().unwrap_or("").to_string(),
                                    b["name"].clone(),
                                );
                            } else if b["type"] == "tool_result"
                                && b["content"] != PLACEHOLDER
                                && let Some(n) = uses.get(b["tool_use_id"].as_str().unwrap_or(""))
                                && !excluded.contains(n)
                            {
                                results.push((i, j));
                            }
                        }
                    }
                }
                let kind = edit["trigger"]["type"].as_str().unwrap_or("input_tokens");
                require(
                    matches!(kind, "input_tokens" | "tool_uses"),
                    "Unsupported clear trigger",
                )?;
                let threshold = number(edit, "trigger", kind, 100000, 1)?;
                let measured = if kind == "tool_uses" {
                    results.len() as u64
                } else {
                    estimate(
                        &json!({"messages":raw["messages"],"system":raw["system"],"tools":raw["tools"]}),
                    )?
                };
                if measured < threshold {
                    continue;
                }
                let candidates = &results[..results.len().saturating_sub(keep)];
                let mut cleared = 0;
                for (i, j) in candidates {
                    cleared += estimate(&raw["messages"][*i]["content"][*j]["content"])?
                        .saturating_sub(estimate(&json!(PLACEHOLDER))?);
                }
                if candidates.is_empty()
                    || cleared < number(edit, "clear_at_least", "input_tokens", 0, 0)?
                {
                    continue;
                }
                for (i, j) in candidates {
                    raw["messages"][*i]["content"][*j]["content"] = PLACEHOLDER.into();
                }
                applied.push(json!({"type":"clear_tool_uses_20250919","cleared_tool_uses":candidates.len(),"cleared_input_tokens":cleared}));
            }
            _ => {
                return Err(Error::bad(
                    "Unsupported context edit; use client-side compaction",
                ));
            }
        }
    }
    Ok(applied)
}
