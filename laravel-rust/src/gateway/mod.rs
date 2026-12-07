//! The gateway's configuration and policies, loaded once and shared by every
//! request.
mod config;
mod policy;

use laravel::container::singleton;

pub use config::{Api, Config, Operation, Subscription};
pub use policy::{Policies, Reply, Step};

pub struct Gateway {
    pub config: Config,
}

#[singleton]
async fn gateway() -> laravel::Result<Gateway> {
    let path = std::env::var("APIM_CONFIG_PATH").unwrap_or_else(|_| "bench/config.json".into());
    let text = std::fs::read_to_string(&path)
        .map_err(|error| laravel::Error::msg(format!("cannot read {path}: {error}")))?;
    let config = Config::parse(&text).map_err(laravel::Error::msg)?;

    Ok(Gateway { config })
}
