#[path = "support/cases.rs"]
mod cases;
use serde_json::{Value, json};

fn normalized(value: Value, key: &str) -> Value {
    match value {
        Value::Object(o) => Value::Object(
            o.into_iter()
                .filter(|(k, _)| k != "context" && k != "created_at")
                .map(|(k, v)| {
                    let v = normalized(v, &k);
                    (k, v)
                })
                .collect(),
        ),
        Value::Array(a) => {
            let mut a: Vec<_> = a.into_iter().map(|v| normalized(v, "")).collect();
            if key == "custom" {
                a.sort_by_key(Value::to_string);
            }
            a.into()
        }
        Value::String(s) => {
            for prefix in ["resp_", "msg_", "rs_", "fc_", "ct_", "tsc_", "lsh_"] {
                if s.strip_prefix(prefix)
                    .is_some_and(|v| v.len() == 32 && v.bytes().all(|c| c.is_ascii_hexdigit()))
                {
                    return format!("{prefix}ID").into();
                }
            }
            if key=="content"&&s.starts_with("Agent communication (not a direct user instruction). Sender, recipient and message data:\n"){return json!({"agent_data":normalized(serde_json::from_str(s.split_once('\n').unwrap().1).unwrap(),"")})}
            if matches!(key, "arguments" | "output" | "content")
                && let Ok(v) = serde_json::from_str::<Value>(&s)
            {
                return normalized(v, "");
            }
            s.into()
        }
        v => v,
    }
}

#[test]
fn python_protocol_contracts() {
    let mut count = 0;
    for (index, line) in include_str!("fixtures/contracts.jsonl").lines().enumerate() {
        let case: Value = serde_json::from_str(line).unwrap();
        match (case.get("error"), cases::run(case.clone())) {
            (Some(expected), Err(actual)) => {
                assert_eq!(expected["status"], actual.status, "case {index}: {actual}")
            }
            (None, Ok(actual)) => {
                let result = if case["op"] == "events" {
                    actual["result"].clone()
                } else {
                    actual.clone()
                };
                assert_eq!(
                    normalized(case["expected"].clone(), ""),
                    normalized(result, ""),
                    "case {index}: result"
                );
                if let Some(events) = case.get("events") {
                    assert_eq!(
                        normalized(events.clone(), ""),
                        normalized(actual["events"].clone(), ""),
                        "case {index}: SSE events"
                    );
                }
            }
            (expected, actual) => {
                panic!("case {index}: expected error {expected:?}, got {actual:?}")
            }
        }
        count += 1;
    }
    assert_eq!(count, 127);
}

#[test]
fn image_budget_and_session_storage() {
    use codeagent_gateway::{
        backend::{request_sizes, wire_body},
        storage,
    };
    let mut request = json!({"model":"m","messages":[{"role":"user","content":[{"type":"text","text":"保留文本"},{"type":"image_url","image_url":{"url":"data:image/png;base64,ABC"}}]}],"tools":[{"type":"function","function":{"name":"f"}}]});
    let image_size = serde_json::to_vec(&request).unwrap().len();
    let padding = "x".repeat(4 * 1024 * 1024 - image_size);
    request["padding"] = padding.into();
    let original = request.clone();
    let wire = wire_body(&mut request).unwrap();
    assert_eq!(
        request["messages"][0]["content"][0],
        original["messages"][0]["content"][0]
    );
    assert_eq!(
        request["messages"][0]["content"][1],
        json!({"type":"text","text":""})
    );
    assert_eq!(request["tools"], original["tools"]);
    assert_eq!(request_sizes(&request, wire.len())["image_count"], 0);
    let dir = std::env::temp_dir().join(format!("codeagent-rust-test-{}", uuid::Uuid::new_v4()));
    let path = dir.join("session.json");
    let value = json!({"account":"fixture","access_token":"fixture","expires":9999999999u64});
    storage::save(&path, &value).unwrap();
    assert_eq!(storage::load(&path).unwrap(), value);
    storage::save(&path, &json!({"new":"value"})).unwrap();
    assert_eq!(storage::load(&path).unwrap(), json!({"new":"value"}));
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn malformed_options_and_upstream_tools_are_rejected() {
    use codeagent_gateway::{output::Output, protocol};
    for options in [
        json!({"reasoning":{"summary":"invalid"}}),
        json!({"reasoning":{"context":true}}),
        json!({"text":{"verbosity":99}}),
        json!({"text":{"unknown":true}}),
        json!({"text":{"format":{"type":"json_schema","name":"", "schema":{}}}}),
        json!({"text":{"format":{"type":"json_schema","name":"s", "schema":{},"strict":1}}}),
    ] {
        let mut request = json!({"model":"m","input":"hello"});
        request
            .as_object_mut()
            .unwrap()
            .extend(options.as_object().unwrap().clone());
        assert_eq!(
            protocol::parse("responses", request).err().unwrap().status,
            400
        );
    }
    for call in [
        json!({"index":-1,"function":{"arguments":"{}"}}),
        json!({"index":0,"function":{"arguments":{}}}),
        json!({"index":0,"id":42}),
    ] {
        let req = protocol::parse("responses", json!({"model":"m","input":"hello"})).unwrap();
        let mut output = Output::new(req);
        assert_eq!(
            output
                .chunk(json!({"choices":[{"delta":{"tool_calls":[call]}}]}))
                .err()
                .unwrap()
                .status,
            502
        );
    }
}

#[test]
fn nullable_reasoning_content_replays_summary() {
    use codeagent_gateway::protocol;
    for item in [
        json!({"type":"reasoning","content":null,"summary":[{"type":"summary_text","text":"保留思考"}]}),
        json!({"type":"reasoning","content":[],"summary":[{"type":"summary_text","text":"保留思考"}]}),
        json!({"type":"reasoning","summary":[{"type":"summary_text","text":"保留思考"}]}),
        json!({"type":"reasoning","content":[{"type":"reasoning_text","text":"保留思考"}],"summary":[]}),
    ] {
        let req = protocol::parse(
            "responses",
            json!({"model":"m","input":[item,{"role":"user","content":"继续"}]}),
        )
        .unwrap();
        assert_eq!(req.body["messages"][0]["reasoning_content"], "保留思考");
    }
    for item in [
        json!({"type":"reasoning","content":null,"summary":null}),
        json!({"type":"reasoning"}),
    ] {
        let req = protocol::parse(
            "responses",
            json!({"model":"m","input":[item,{"role":"user","content":"继续"}]}),
        )
        .unwrap();
        assert_eq!(req.body["messages"].as_array().unwrap().len(), 1);
    }
    let req = protocol::parse(
        "responses",
        json!({"model":"m","input":[{"type":"reasoning","content":"invalid"},{"role":"user","content":"继续"}]}),
    );
    assert_eq!(req.err().unwrap().status, 400);
}
