//! The subset of the simulator's JSON configuration the gateway slice reads:
//! APIs, their operations, products and subscriptions.
use std::collections::HashMap;

use serde::Deserialize;

use super::policy::Policies;

#[derive(Deserialize, Default)]
pub struct Config {
    #[serde(default)]
    pub apis: HashMap<String, Api>,
    #[serde(default)]
    pub products: HashMap<String, Product>,
    #[serde(default)]
    pub subscription: SubscriptionSettings,
}

#[derive(Deserialize)]
pub struct Api {
    pub path: String,
    pub upstream_base_url: String,
    #[serde(default)]
    pub upstream_path_prefix: String,
    #[serde(default)]
    pub products: Vec<String>,
    #[serde(default)]
    policies_xml: Option<String>,
    #[serde(default)]
    pub operations: HashMap<String, Operation>,
    #[serde(skip)]
    pub policies: Policies,
}

#[derive(Deserialize)]
pub struct Operation {
    pub method: String,
    pub url_template: String,
}

#[derive(Deserialize)]
pub struct Product {
    #[serde(default)]
    pub require_subscription: bool,
}

#[derive(Deserialize, Default)]
pub struct SubscriptionSettings {
    #[serde(default)]
    pub header_names: Vec<String>,
    #[serde(default)]
    pub query_param_names: Vec<String>,
    #[serde(default)]
    pub subscriptions: HashMap<String, Subscription>,
}

#[derive(Deserialize)]
pub struct Subscription {
    pub id: String,
    pub keys: Keys,
    #[serde(default)]
    pub products: Vec<String>,
}

#[derive(Deserialize)]
pub struct Keys {
    pub primary: String,
    pub secondary: String,
}

impl Config {
    pub fn parse(text: &str) -> Result<Self, String> {
        let mut config: Self = serde_json::from_str(text).map_err(|error| error.to_string())?;

        for (id, api) in &mut config.apis {
            api.path = api.path.trim_matches('/').to_lowercase();
            if let Some(xml) = &api.policies_xml {
                api.policies = Policies::parse(xml).map_err(|error| format!("api {id}: {error}"))?;
            }
        }
        if config.subscription.header_names.is_empty() {
            config.subscription.header_names = vec!["Ocp-Apim-Subscription-Key".into()];
        }
        if config.subscription.query_param_names.is_empty() {
            config.subscription.query_param_names = vec!["subscription-key".into()];
        }

        Ok(config)
    }

    /// The API whose path the request is under (the longest wins), with what
    /// follows that path.
    pub fn api_for<'a>(&self, path: &'a str) -> Option<(&str, &Api, &'a str)> {
        let lowered = path.to_lowercase();

        self.apis
            .iter()
            .filter(|(_, api)| {
                lowered
                    .strip_prefix('/')
                    .and_then(|rest| rest.strip_prefix(api.path.as_str()))
                    .is_some_and(|rest| rest.is_empty() || rest.starts_with('/'))
            })
            .max_by_key(|(_, api)| api.path.len())
            .map(|(id, api)| (id.as_str(), api, &path[api.path.len() + 1..]))
    }

    pub fn subscription_for(&self, key: &str) -> Option<&Subscription> {
        self.subscription
            .subscriptions
            .values()
            .find(|subscription| subscription.keys.primary == key || subscription.keys.secondary == key)
    }

    /// An API needs a key unless one of its products is open.
    pub fn requires_subscription(&self, api: &Api) -> bool {
        !api.products.is_empty()
            && api
                .products
                .iter()
                .all(|id| self.products.get(id).is_some_and(|product| product.require_subscription))
    }
}

impl Api {
    pub fn operation_for(&self, method: &str, rest: &str) -> Option<&Operation> {
        self.operations
            .values()
            .find(|operation| operation.method.eq_ignore_ascii_case(method) && operation.matches(rest))
    }
}

impl Operation {
    /// Compares a path with the template segment by segment; `{name}` takes
    /// any one segment, and a query in the template is ignored.
    fn matches(&self, rest: &str) -> bool {
        let template = self.url_template.split('?').next().unwrap_or_default();
        let mut wanted = template.trim_matches('/').split('/');
        let mut given = rest.trim_matches('/').split('/');

        loop {
            match (wanted.next(), given.next()) {
                (None, None) => return true,
                (Some(want), Some(got)) => {
                    let parameter = want.starts_with('{') && want.ends_with('}');
                    if !(parameter && !got.is_empty() || want.eq_ignore_ascii_case(got)) {
                        return false;
                    }
                }
                _ => return false,
            }
        }
    }
}
