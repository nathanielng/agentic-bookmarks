"""Cloud sync (PLAN06): the Mac's library is the master. It publishes a snapshot; the cloud sends back
operations (small change records), which are applied here. Each side of the store has one writer."""
