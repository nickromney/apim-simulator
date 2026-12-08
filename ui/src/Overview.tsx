type Props = {
  gateway: string;
  counts: readonly { label: string; count: number; onOpen: () => void }[];
  hasApi: boolean;
  hasCalled: boolean;
  onTest: () => void;
  onTraces: () => void;
  onPolicy: () => void;
};

/** Where a first visit starts: what is here, and four things to try in order. */
export function Overview({ gateway, counts, hasApi, hasCalled, onTest, onTraces, onPolicy }: Props) {
  const steps = [
    {
      title: "Connect",
      text: `This console is managing the gateway at ${gateway}.`,
      done: true,
    },
    {
      title: hasApi ? "Make a call" : "Add an API",
      text: hasApi
        ? "Pick an operation and choose Send request. The console fills in an example for you."
        : "This gateway has no APIs yet. Add one to have something to call.",
      done: hasCalled,
      action: hasApi ? "Open the test form" : "Open APIs",
      onAction: onTest,
    },
    {
      title: "See what happened",
      text: "Every call is listed with the reason for its status. Open a traced one to see each policy run.",
      action: "Open request traces",
      onAction: onTraces,
    },
    {
      title: "Change a policy",
      text: "Edit the policy, then choose Save and resend to see what your change did to the response.",
      action: "Open the policy editor",
      onAction: onPolicy,
    },
  ];
  return (
    <div className="overview">
      <section aria-labelledby="overview-steps">
        <h3 id="overview-steps">Try these first</h3>
        <ol className="overview-steps">
          {steps.map((step) => (
            <li key={step.title}>
              <h4>
                {step.title}
                {step.done ? <span className="step-done"> ✓ Done</span> : null}
              </h4>
              <p>{step.text}</p>
              {step.action ? (
                <button type="button" className="secondary-button" onClick={step.onAction}>
                  {step.action}
                </button>
              ) : null}
            </li>
          ))}
        </ol>
      </section>
      <section aria-labelledby="overview-counts">
        <h3 id="overview-counts">On this gateway</h3>
        <ul className="overview-counts">
          {counts.map(({ label, count, onOpen }) => (
            <li key={label}>
              <button type="button" onClick={onOpen}>
                <strong>{count}</strong> {label}
              </button>
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}
