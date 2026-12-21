# Models and accounts

A user drafts a report through a work gateway and wants a second model to check the charts. That model appears under both a work account and a personal subscription. OURO keeps the conversation usable across a change of model while letting the user choose which service and account will receive the next request.

## Choose the connection along with the model

A model name alone cannot tell the user who receives a request. OURO pairs a provider, which describes the connection, with an endpoint, which describes the model and its capabilities there. This takes more setup than choosing a name from a list. It makes two otherwise identical choices distinguishable.

Presets save the user from entering familiar settings. A preset cannot establish what an account can access. OURO leaves existing connections in place when presets change, even though the user may occasionally need to update one deliberately.

## Distinguish a saved choice from available access

The user can inspect a connection and see whether a managed sign-in is present without contacting the service. That local check is useful when the machine is offline or the user is deciding whether to send any data. Only the service can confirm that the account has access to a particular model.

A live check can resolve that uncertainty, but it may consume quota. Keeping the two checks separate lets the user decide when that cost is worth paying.

## Keep sign-in tied to the user's choice

Renaming a connection while a browser login is underway changes little. Redirecting it could change who receives the credential. OURO checks that the original choice still applies before saving a managed sign-in and restricts its use to the intended destination. A conflict may require another login.

Several connections can share a sign-in. Removing one connection leaves the others usable. Signing out locally affects all of them, so users can inspect those relationships before acting. If the subscription expires, quietly switching to a metered account could put the report on a different bill. OURO leaves that choice to the user, even if work has to stop.

## Carry evidence across a switch

A request in progress stays with its original route. For the next decision, OURO can present saved messages, tool calls and results to the newly selected model. Extra information a service returns to help it continue a response may be useful only with a compatible model and account. Keeping ordinary conversation history separately lets the user switch without sending incompatible private state along.

Two services that understand the same request format can still differ in what they accept. A chart can remain in the conversation as a reference even when the selected model cannot see the image. Changing models can change the evidence available for the answer.
