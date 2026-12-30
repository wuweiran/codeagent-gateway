//! Offline MFA interaction exercise. No accounts, network or session storage.
use crossterm::{
    event::{self, Event, KeyCode, KeyEvent, KeyEventKind, KeyModifiers},
    terminal,
};
use std::{
    io::{self, IsTerminal, Write},
    time::{Duration, Instant},
};

const TEST_CODE: &str = "012345";
const WINDOW: Duration = Duration::from_secs(300);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Outcome {
    Accepted,
    Rejected,
    Expired,
    Cancelled,
}

#[derive(Default)]
struct Prompt {
    // Only keep whether each position matched the public test pattern.
    matches: Vec<bool>,
    outcome: Option<Outcome>,
}

impl Prompt {
    fn update(&mut self, elapsed: Duration, key: Option<KeyEvent>) -> Option<Outcome> {
        if self.outcome.is_some() {
            return self.outcome;
        }
        if elapsed >= WINDOW {
            self.outcome = Some(Outcome::Expired);
            return self.outcome;
        }
        let key = key.filter(|k| k.kind == KeyEventKind::Press)?;
        match key.code {
            KeyCode::Esc => self.outcome = Some(Outcome::Cancelled),
            KeyCode::Char('c' | 'C') if key.modifiers.contains(KeyModifiers::CONTROL) => {
                self.outcome = Some(Outcome::Cancelled);
            }
            KeyCode::Char(c) if c.is_ascii_digit() && self.matches.len() < TEST_CODE.len() => {
                self.matches
                    .push(TEST_CODE.as_bytes()[self.matches.len()] == c as u8);
            }
            KeyCode::Backspace => {
                self.matches.pop();
            }
            KeyCode::Enter if self.matches.len() == TEST_CODE.len() => {
                self.outcome = Some(if self.matches.iter().all(|&ok| ok) {
                    Outcome::Accepted
                } else {
                    Outcome::Rejected
                });
            }
            _ => {}
        }
        self.outcome
    }
}

struct RawTerminal;
impl Drop for RawTerminal {
    fn drop(&mut self) {
        let _ = terminal::disable_raw_mode();
    }
}

fn run() -> io::Result<Outcome> {
    terminal::enable_raw_mode()?;
    let _guard = RawTerminal;
    let started = Instant::now();
    let mut prompt = Prompt::default();
    let mut out = io::stderr().lock();
    loop {
        write!(
            out,
            "\r模拟验证码（6 位） {}   ",
            "*".repeat(prompt.matches.len())
        )?;
        out.flush()?;
        let remaining = WINDOW.saturating_sub(started.elapsed());
        if remaining.is_zero() || !event::poll(remaining)? {
            return Ok(Outcome::Expired);
        }
        let key = match event::read()? {
            Event::Key(k) => Some(k),
            _ => None,
        };
        if let Some(result) = prompt.update(started.elapsed(), key) {
            return Ok(result);
        }
    }
}

fn main() -> io::Result<()> {
    if !io::stdin().is_terminal() || !io::stderr().is_terminal() {
        return Err(io::Error::other("请在交互式终端运行"));
    }
    eprintln!("离线 MFA 演示，不会登录账号。仅输入测试码 {TEST_CODE}，请勿输入真实验证码。");
    eprintln!("5 分钟内按回车提交一次，退格修改，Esc 或 Ctrl+C 取消。");
    let result = run();
    eprintln!();
    eprintln!(
        "{}",
        match result? {
            Outcome::Accepted => "模拟验证通过。",
            Outcome::Rejected => "模拟验证失败，本次演示已结束。",
            Outcome::Expired => "模拟验证已超时。",
            Outcome::Cancelled => "已取消模拟验证。",
        }
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    fn press(p: &mut Prompt, key: KeyCode) -> Option<Outcome> {
        p.update(Duration::ZERO, Some(KeyEvent::from(key)))
    }
    fn type_text(p: &mut Prompt, text: &str) {
        for c in text.chars() {
            press(p, KeyCode::Char(c));
        }
    }

    #[test]
    fn ignores_empty_short_and_non_digit_input_and_supports_correction() {
        let mut p = Prompt::default();
        assert_eq!(press(&mut p, KeyCode::Enter), None);
        type_text(&mut p, " 0a12-34");
        assert_eq!(press(&mut p, KeyCode::Enter), None);
        type_text(&mut p, "9");
        press(&mut p, KeyCode::Backspace);
        type_text(&mut p, "5");
        assert_eq!(press(&mut p, KeyCode::Enter), Some(Outcome::Accepted));
    }

    #[test]
    fn one_submission_only() {
        let mut p = Prompt::default();
        type_text(&mut p, "999999");
        assert_eq!(press(&mut p, KeyCode::Enter), Some(Outcome::Rejected));
        press(&mut p, KeyCode::Backspace);
        type_text(&mut p, TEST_CODE);
        assert_eq!(press(&mut p, KeyCode::Enter), Some(Outcome::Rejected));
    }

    #[test]
    fn cancellation_and_expiration_are_final() {
        for key in [
            KeyEvent::from(KeyCode::Esc),
            KeyEvent::new(KeyCode::Char('c'), KeyModifiers::CONTROL),
        ] {
            let mut p = Prompt::default();
            assert_eq!(
                p.update(Duration::ZERO, Some(key)),
                Some(Outcome::Cancelled)
            );
            assert_eq!(p.update(WINDOW, None), Some(Outcome::Cancelled));
        }
        let mut p = Prompt::default();
        type_text(&mut p, TEST_CODE);
        assert_eq!(
            p.update(WINDOW, Some(KeyEvent::from(KeyCode::Enter))),
            Some(Outcome::Expired)
        );
    }
}
