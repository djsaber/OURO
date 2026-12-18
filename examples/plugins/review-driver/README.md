# Review driver

Install `examples/plugins/review-driver` and enable `dev.ouro.examples.review_driver` in a home with a working model. In a session, use `/review <request>` to queue work for the `review` driver.

The first model request identifies deliverables and acceptance criteria with tools disabled. Subsequent requests can use tools under the session's permissions. The driver returns each batch of results to the model for checks and corrections until it gives a final answer. After a wait the driver resumes from the recorded results. Each model request can incur charges.

The package also registers the `review-notes` compaction strategy. Both extensions are defined in [plugin.py](plugin.py).
