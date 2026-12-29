//! Opt-in local inference, one consumer per Host, no lock held across HTTP.
use super::{db, Host};
use std::{env, time::Duration};
use tokio::time::sleep;

pub struct Local {
    pub owner: String,
    pub(crate) port: u16,
    pub(crate) name: String,
    timeout: Duration,
}

impl Local {
    pub fn load(accounts: Option<&crate::auth::Accounts>) -> Result<Option<Self>, &'static str> {
        const INVALID: &str =
            "Check AGENT_OS_MODEL_OWNER, AGENT_OS_MODEL_PORT and AGENT_OS_MODEL_NAME";
        let keys = [
            "AGENT_OS_MODEL_OWNER",
            "AGENT_OS_MODEL_PORT",
            "AGENT_OS_MODEL_NAME",
        ];
        if keys.iter().all(|k| env::var_os(k).is_none()) {
            return Ok(None);
        }
        let [Ok(owner), Ok(port), Ok(name)] = keys.map(env::var) else {
            return Err(INVALID);
        };
        let port = port.parse::<u16>().map_err(|_| INVALID)?;
        if port == 0
            || !db::valid_name(&name)
            || !accounts
                .ok_or(INVALID)?
                .users()
                .iter()
                .any(|(uid, _)| uid == &owner)
        {
            return Err(INVALID);
        }
        let seconds = match env::var("AGENT_OS_MODEL_TIMEOUT_SECS") {
            Err(env::VarError::NotPresent) => 60,
            value => value
                .ok()
                .and_then(|v| v.parse::<u64>().ok())
                .filter(|n| (1..=900).contains(n))
                .ok_or("AGENT_OS_MODEL_TIMEOUT_SECS must be 1..900")?,
        };
        Ok(Some(Self {
            owner,
            port,
            name,
            timeout: Duration::from_secs(seconds),
        }))
    }

    pub async fn run(self, host: Host) {
        let mut wake = host.work.subscribe();
        let mut delay = 1;
        loop {
            let owner = self.owner.clone();
            match host
                .db
                .call(move |c| crate::placement::next(c, &owner))
                .await
            {
                Ok(None) => {
                    if wake.changed().await.is_err() {
                        return;
                    }
                    continue;
                }
                Ok(Some(req)) => {
                    let job = req.job;
                    match if req.port == 0 {
                        Err(crate::model::Failure::Connection)
                    } else {
                        crate::model::answer(req.port, &req.model, &req.prompt, self.timeout).await
                    } {
                        Ok(answer) => {
                            let owner = self.owner.clone();
                            if host
                                .db
                                .call(move |c| db::model_answer(c, &owner, &job, &answer))
                                .await
                                .is_ok()
                            {
                                host.notify();
                                delay = 1;
                                continue;
                            }
                            eprintln!("本地模型已响应，但写入失败，将重试");
                        }
                        Err(_) if !req.legacy => {
                            let owner = self.owner.clone();
                            let id = job.id;
                            if host
                                .db
                                .call(move |c| crate::placement::fail(c, &owner, id))
                                .await
                                .is_ok()
                            {
                                host.notify();
                                continue;
                            }
                        }
                        Err(error) => {
                            eprintln!("本地模型请求失败 {error:?}，将在 {delay} 秒后重试")
                        }
                    }
                }
                Err(_) => eprintln!("本地模型队列暂不可读"),
            }
            sleep(Duration::from_secs(delay)).await;
            delay = (delay * 2).min(30);
        }
    }
}
