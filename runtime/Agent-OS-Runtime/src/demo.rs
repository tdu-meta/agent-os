//! Explicit offline fixtures, separate from message routing.
use std::{
    io::{self, Read, Write},
    time::Duration,
};
pub fn answer(question: &str) -> Option<&'static str> {
    let q = question
        .trim()
        .trim_end_matches(['?', '？', '。'])
        .to_ascii_lowercase()
        .replace(' ', "");
    match q.as_str(){
        "mvp"|"mvp是什么意思"|"什么是mvp"|"whatisanmvp"|"whatismvp" =>
          Some("MVP 是最小可行产品（Minimum Viable Product）。用最少的功能验证一个关键假设，再根据试用结果迭代。"),
        "ping"=>Some("pong"),
        _=>None
    }
}
pub(super) fn items(notes: &str) -> Vec<String> {
    notes
        .lines()
        .map(|s| s.trim().trim_start_matches(['-', '*', '•', ' ']))
        .filter_map(|line| {
            ["待办：", "待办:", "TODO:", "TODO：", "[ ]"]
                .iter()
                .find_map(|prefix| line.strip_prefix(prefix))
        })
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .take(3)
        .enumerate()
        .map(|(i, s)| format!("{}. {}", i + 1, s))
        .collect()
}

pub fn worker() -> io::Result<()> {
    let mut notes = String::new();
    io::stdin().read_to_string(&mut notes)?;
    let ms = std::env::var("DEMO_MS")
        .ok()
        .and_then(|n| n.parse::<u64>().ok())
        .unwrap_or(10000)
        .min(30000);
    std::thread::sleep(Duration::from_millis(ms / 2));
    let lines = items(&notes);
    let mut output = io::stdout().lock();
    writeln!(output, "progress")?;
    output.flush()?;
    std::thread::sleep(Duration::from_millis(ms - ms / 2));
    if lines.is_empty() {
        writeln!(output, "请用「待办：」或「TODO:」标记会议记录中的行动项。")?;
        output.flush()?;
        std::process::exit(2);
    }
    writeln!(
        output,
        "已整理 {} 条待办\n{}",
        lines.len(),
        lines.join("\n")
    )?;
    Ok(())
}

#[test]
fn explicit_only() {
    assert_eq!(
        items("会议\n- 待办：一\nTODO: 二\n* [ ] 三\nTODO: 四"),
        ["1. 一", "2. 二", "3. 三"]
    );
    assert!(items("普通文字").is_empty());
    assert!(answer("MVP 是什么意思？").is_some());
    assert!(answer("明天天气如何？").is_none());
}
