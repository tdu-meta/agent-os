//! A fixed two-way fork for the local, read-only demo. The original task owns
//! both children and is the only task with a queued callback or terminal event.
use super::{child, Host, Job, Subject};

#[derive(Clone, Copy, Debug)]
pub(super) struct Branch {
    pub label: &'static str,
    pub simulate_timeout: bool,
}

pub(super) fn parse(input: &str) -> Result<Option<[(&str, Branch); 2]>, &'static str> {
    let mut lines = input.trim().lines().map(str::trim);
    let header = lines.next().unwrap_or_default();
    if header.split_whitespace().next() != Some("/parallel") {
        return Ok(None);
    }
    let late = match header {
        "/parallel" => None,
        "/parallel timeout=A" => Some("A"),
        "/parallel timeout=B" => Some("B"),
        _ => return Err("首行请用 /parallel，演示单路超时可加 timeout=A 或 timeout=B。"),
    };
    let (Some(a), Some(b), None) = (lines.next(), lines.next(), lines.next()) else {
        return Err("请在 /parallel 后另起两行，每行写一个 TODO: 子任务。");
    };
    if a.is_empty() || b.is_empty() {
        return Err("子任务不能为空。");
    }
    let branch = |label| Branch {
        label,
        simulate_timeout: late == Some(label),
    };
    Ok(Some([(a, branch("A")), (b, branch("B"))]))
}

fn combine(a: Result<String, String>, b: Result<String, String>) -> Result<String, String> {
    let failed = a.is_err() && b.is_err();
    let describe = |label: &str, result| match result {
        Ok(body) => format!("Worker {label}\n{body}"),
        Err(reason) => format!("Worker {label} 缺项（{reason}）"),
    };
    let summary = format!("{}\n\n{}", describe("A", a), describe("B", b));
    if failed {
        Err(summary)
    } else {
        Ok(summary)
    }
}

pub(super) async fn execute(host: &Host, job: Job, subject: Subject) -> Result<String, String> {
    let Some([(a, left), (b, right)]) = parse(&job.input)? else {
        return child(host, job, subject, None)
            .await
            .unwrap_or_else(io_error);
    };
    // Never bypass the per-owner worker quota, including on replay after restart.
    if host.accounts.is_some() || subject.0.is_some() {
        return Err("并行演示仅限单用户模式。".into());
    }
    let task = |input: &str| Job {
        id: job.id,
        input: input.to_owned(),
    };
    // Leave headroom below the parent deadline so one stalled process cannot
    // discard its sibling's completed result. child uses kill_on_drop.
    let run = |job, branch| async move {
        match tokio::time::timeout(
            std::time::Duration::from_secs(35),
            child(host, job, Subject(None), Some(branch)),
        )
        .await
        {
            Ok(r) => r.unwrap_or_else(io_error),
            Err(_) => Err("超时，已停止该进程。".into()),
        }
    };
    let (ra, rb) = tokio::join!(run(task(a), left), run(task(b), right));
    combine(ra, rb)
}

fn io_error(e: std::io::Error) -> Result<String, String> {
    Err(format!("Worker 读写失败。{e}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn explicit_two_branch_commands_only() {
        assert!(parse("TODO: x\nTODO: y").unwrap().is_none());
        assert!(parse("/parallelism").unwrap().is_none());
        for bad in [
            "/parallel",
            "/parallel\none",
            "/parallel\na\n\nb",
            "/parallel timeout=C\na\nb",
            "/parallel\na\nb\nc",
        ] {
            assert!(parse(bad).is_err());
        }
        let [(a, left), (b, right)] = parse("/parallel timeout=A\r\nTODO: 一\r\nTODO: 二\r\n")
            .unwrap()
            .unwrap();
        assert_eq!((a, b), ("TODO: 一", "TODO: 二"));
        assert!(left.simulate_timeout && !right.simulate_timeout);
    }
    #[test]
    fn partial_success_preserves_missing_branch() {
        let summary = combine(Err("超时".into()), Ok("done".into())).unwrap();
        assert!(summary.contains("Worker A 缺项（超时）"));
        assert!(summary.ends_with("Worker B\ndone"));
        assert!(combine(Err("A".into()), Err("B".into())).is_err());
    }
}
