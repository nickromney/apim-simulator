use laravel::Application;
use laravel::foundation::ApplicationBuilder;

use crate::routes;

pub fn configure() -> ApplicationBuilder {
    Application::configure()
        .with_routing(|routing, _| {
            routing.api(routes::api::routes).api_prefix("");
        })
        // A gateway answers for whatever host its APIs are published on, so the
        // production check against APP_URL's host is turned off.
        .with_middleware(|middleware, _| {
            middleware.trust_hosts(["*"]);
        })
}
