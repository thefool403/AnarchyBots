# Events, dispatcher and polling

Typed events for every upstream type plus `UnknownEvent`, filters, the bounded dispatcher, de-duplication, and the polling worker. Delivery is **at-least-once**: the SDK de-duplicates on `event_id` and advances the cursor only after handling.

::: AnarchyBots.events
