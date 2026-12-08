/** What a workspace is here, for a page whose list starts empty. */
export function WorkspacesIntro() {
  return (
    <div className="page-intro">
      <p>
        A workspace lets one team run its own part of a shared service. It owns APIs, products, subscriptions, named
        values, backends and policy fragments, and nothing outside it can use them. Most simulators do not need one: if
        you are on your own, leave this list empty.
      </p>
      <p>
        <strong>Workspace gateways are simplified.</strong> On Azure, one is separate infrastructure with its own
        network and scaling. Here it is a host name on this simulator, such as <code>orders-gw.gateway.localhost</code>:
        it decides which APIs answer, but adds no capacity or network isolation.
      </p>
      <details>
        <summary>How workspaces work here, and how Azure differs</summary>
        <ul>
          <li>
            <strong>Policies:</strong> a workspace policy runs after the global policy and before product, API and
            operation policies.
          </li>
          <li>
            <strong>Isolation:</strong> the gateway refuses a save that uses another workspace's resources. Users and
            groups stay shared.
          </li>
          <li>
            <strong>Adding resources:</strong> this page creates the workspace. To put an API or product in it, include{" "}
            <code>"workspace": "&lt;workspace ID&gt;"</code> when you save it through the management API.
          </li>
          <li>
            <strong>Deleting:</strong> a workspace that still owns resources is not deleted. The Azure portal deletes
            them with it.
          </li>
        </ul>
      </details>
      <p>
        <a href="https://github.com/nickromney/apim-simulator/blob/main/docs/WORKSPACES.md">
          Try the two-team example ↗
        </a>{" "}
        ·{" "}
        <a href="https://learn.microsoft.com/en-us/azure/api-management/workspaces-overview">
          Workspaces on Microsoft Learn ↗
        </a>
      </p>
    </div>
  );
}
