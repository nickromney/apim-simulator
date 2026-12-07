use laravel::http::client;
use laravel::testing::prelude::*;

const KEY: (&str, &str) = ("Ocp-Apim-Subscription-Key", "hello-demo-key");

#[laravel::test]
async fn an_open_api_is_forwarded_without_a_key(app: Application) {
    let http = client::fake().with("127.0.0.1:3120/api/hello", "from the backend");

    app.get("/open/hello").await.assert_ok().assert_see("from the backend");

    http.assert_sent_count(1);
}

#[laravel::test]
async fn a_product_api_refuses_a_missing_or_wrong_key(app: Application) {
    let http = client::fake();

    app.get("/hello/hello").await.assert_status(401).assert_see("missing subscription key");
    app.get("/hello/hello").header(KEY.0, "wrong").await.assert_status(401).assert_see("invalid subscription key");

    http.assert_sent_count(0);
}

#[laravel::test]
async fn policies_change_the_request_and_the_response(app: Application) {
    let http = client::fake();

    app.get("/hello/items/42?page=2")
        .header(KEY.0, KEY.1)
        .await
        .assert_ok()
        .assert_header("x-hello-policy", "applied");

    http.assert_sent(|request| {
        request.url().ends_with("/api/items/42?page=2&source=gateway")
            && request.header("x-gateway") == Some("apim")
    });
}

#[laravel::test]
async fn an_unknown_api_or_operation_is_not_found(app: Application) {
    app.get("/nowhere/x").await.assert_status(404);
    app.get("/hello/nothing").header(KEY.0, KEY.1).await.assert_status(404);
}

#[laravel::test]
async fn return_response_answers_without_the_backend(app: Application) {
    let http = client::fake();

    app.get("/canned/reply").await.assert_ok().assert_see(r#"{"canned":true}"#);

    http.assert_sent_count(0);
}
