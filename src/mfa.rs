//! Local terminal interaction and response parsing for MFA. No network I/O.
use crossterm::{
    event::{self, Event, KeyCode, KeyEvent, KeyEventKind, KeyModifiers},
    terminal,
};
use serde_json::Value;
use std::{
    io::{self, IsTerminal, Write},
    time::{Duration, Instant},
};

const WINDOW: Duration = Duration::from_secs(300);

/// Classification only. Do not retain challenge credentials in diagnostics.
pub(crate) enum PasswordOutcome {
    Success,
    MfaRequired,
}

struct RawTerminal;

impl Drop for RawTerminal {
    fn drop(&mut self) {
        let _ = terminal::disable_raw_mode();
    }
}

enum Step {
    Continue,
    Submit,
    Cancel,
}

fn step(key: &KeyEvent, digits: &mut String) -> Step {
    if key.kind != KeyEventKind::Press {
        return Step::Continue;
    }
    match key.code {
        KeyCode::Esc => Step::Cancel,
        KeyCode::Char('c' | 'C') if key.modifiers.contains(KeyModifiers::CONTROL) => Step::Cancel,
        KeyCode::Char(c) if c.is_ascii_digit() && digits.len() < 12 => {
            digits.push(c);
            Step::Continue
        }
        KeyCode::Backspace => {
            digits.pop();
            Step::Continue
        }
        KeyCode::Enter if !digits.is_empty() => Step::Submit,
        _ => Step::Continue,
    }
}

pub enum CodeEntry {
    Submitted(String),
    Cancelled,
    Expired,
}

/// Prompt after delivery. Requires an interactive terminal and blocks for up to five minutes.
pub fn prompt_code(mask_hint: &str) -> io::Result<CodeEntry> {
    if !io::stdin().is_terminal() || !io::stderr().is_terminal() {
        return Err(io::Error::other("请在交互式终端运行"));
    }
    let hint = mask_hint.trim();
    let hint = if hint.is_empty() || hint.chars().any(char::is_control) {
        "已绑定的手机或邮箱"
    } else {
        hint
    };
    eprintln!("验证码已发送到 {hint}");
    eprintln!("输入数字验证码后回车提交，退格修改，Esc 或 Ctrl+C 取消（5 分钟内有效）。");
    terminal::enable_raw_mode()?;
    let _guard = RawTerminal;
    let started = Instant::now();
    let mut digits = String::new();
    let mut out = io::stderr().lock();
    let result = loop {
        write!(out, "\r验证码：{:<12}", "*".repeat(digits.len()))?;
        out.flush()?;
        let remaining = WINDOW.saturating_sub(started.elapsed());
        if remaining.is_zero() || !event::poll(remaining)? {
            break CodeEntry::Expired;
        }
        let Event::Key(key) = event::read()? else {
            continue;
        };
        if started.elapsed() >= WINDOW {
            break CodeEntry::Expired;
        }
        match step(&key, &mut digits) {
            Step::Continue => {}
            Step::Submit => break CodeEntry::Submitted(digits),
            Step::Cancel => break CodeEntry::Cancelled,
        }
    };
    write!(out, "\r\n")?;
    out.flush()?;
    Ok(result)
}

/// Read the first defined status field. A missing status is accepted.
pub fn send_status_ok(body: &Value) -> bool {
    ["statusCode", "status", "result"]
        .iter()
        .find_map(|key| body.get(*key))
        .is_none_or(|v| v == 0 || v == 200 || matches!(v.as_str(), Some("0" | "200")))
}

/// Return the first nonempty delivery key and its masked destination.
pub fn mask_entry(list: &Value, mask_field: &str) -> Option<(String, String)> {
    list.as_array()?.iter().find_map(|item| {
        let key = item["maskKey"].as_str()?.trim();
        if key.is_empty() {
            return None;
        }
        Some((
            key.to_owned(),
            item[mask_field].as_str().unwrap_or_default().to_owned(),
        ))
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn key(code: KeyCode) -> KeyEvent {
        KeyEvent::from(code)
    }

    #[test]
    fn digits_only_with_correction_and_minimum_length() {
        let mut digits = String::new();
        assert!(matches!(
            step(&key(KeyCode::Enter), &mut digits),
            Step::Continue
        ));
        for c in "0a12-34".chars() {
            step(&key(KeyCode::Char(c)), &mut digits);
        }
        assert_eq!(digits, "01234");
        step(&key(KeyCode::Backspace), &mut digits);
        step(&key(KeyCode::Char('5')), &mut digits);
        assert_eq!(digits, "01235");
        assert!(matches!(
            step(&key(KeyCode::Enter), &mut digits),
            Step::Submit
        ));
    }

    #[test]
    fn cancel_keys_are_final_and_repeats_are_ignored() {
        let mut digits = String::from("1");
        assert!(matches!(
            step(&key(KeyCode::Esc), &mut digits),
            Step::Cancel
        ));
        let ctrl_c = KeyEvent::new(KeyCode::Char('c'), KeyModifiers::CONTROL);
        assert!(matches!(step(&ctrl_c, &mut digits), Step::Cancel));
        for kind in [KeyEventKind::Release, KeyEventKind::Repeat] {
            let mut event = key(KeyCode::Enter);
            event.kind = kind;
            assert!(matches!(step(&event, &mut digits), Step::Continue));
        }
    }

    #[test]
    fn send_status_and_mask_selection() {
        assert!(send_status_ok(&json!({})));
        assert!(send_status_ok(&json!({"statusCode": 0})));
        assert!(send_status_ok(&json!({"status": "200"})));
        assert!(!send_status_ok(&json!({"statusCode": 500})));
        assert!(!send_status_ok(&json!({"result": "denied"})));
        assert_eq!(
            mask_entry(&json!([{"maskKey": "", "maskPhone": "x"}]), "maskPhone"),
            None
        );
        assert_eq!(
            mask_entry(
                &json!([{"maskKey": "k", "maskPhone": "138****"}]),
                "maskPhone"
            ),
            Some(("k".into(), "138****".into()))
        );
    }
}
