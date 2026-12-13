# Review driver

Install `examples/plugins/review-driver` and enable `dev.ouro.examples.review_driver` in a home with a working model. In a session, use `/review <request>` to queue work for the `review` driver.

The driver first asks for a review with tools disabled. It then asks the model to act on the review. The engine executes any proposed calls under the session's permissions. A suspended batch preserves the review notes in a checkpoint. On resume, the driver uses the settled results to finish its response.

The package also registers the `review-notes` compaction strategy. Both extensions are defined in [plugin.py](plugin.py).
