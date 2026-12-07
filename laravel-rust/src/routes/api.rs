use laravel::prelude::*;

use crate::http::handlers::proxy;

/// Every path belongs to the gateway: APIs and operations come from the
/// configuration file, not from this route table.
pub fn routes(route: &mut Router) {
    route.any("/{*path}", proxy::handle);
}
