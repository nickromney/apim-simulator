use laravel::Application;

pub fn create() -> Application {
    crate::configure()
        .for_testing(env!("CARGO_MANIFEST_DIR"))
        .with_envs([
            ("APP_ENV", "testing"),
            ("CACHE_STORE", "memory"),
            ("APIM_CONFIG_PATH", "bench/config.json"),
        ])
        .create()
}
