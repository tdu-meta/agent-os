//! Opt-in local inference, one consumer per Host, no lock held across HTTP.
use super::{db, Host};
use std::{env, time::Duration};
use tokio::time::sleep;

pub struct Local {
    pub owner: String,
    port: u16,
    name: String,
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
        Ok(Some(Self { owner, port, name }))
    }

    pub async fn run(self, host: Host) {
        let mut wake = host.work.subscribe();
        let mut delay = 1;
        loop {
            let owner = self.owner.clone();
            match host.db.call(move |c| db::next_model(c, &owner)).await {
                Ok(None) => {
                    if wake.changed().await.is_err() {
                        return;
                    }
                    continue;
                }
                Ok(Some(job)) => {
                    if let Some(answer) =
                        crate::model::answer(self.port, &self.name, &job.input).await
                    {
                        let owner = self.owner.clone();
                        if host
                            .db
                            .call(move |c| db::model_answer(c, &owner, job.id, &answer))
                            .await
                            .is_ok()
                        {
                            host.notify();
                            delay = 1;
                            continue;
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
