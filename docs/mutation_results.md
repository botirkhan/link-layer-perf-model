# Mutation results

Each bug from `rtl/pcie_dll.sv` is compiled in with `-d BUG_...` and run on the configs `rb_limited`, `data_credits`, `slow_drain`, `ber_dllp_loss`, `ack_blackout` (1 seed(s) each for error configs). A mutant is *caught* when at least one run no longer matches the model, and every run used the requested configuration (the TB echoes it).

| Mutant | What it breaks | Caught | Runs that differ | Example difference |
|---|---|:-:|---:|---|
| `BUG_LCRC_NO_SEQ` | TX LCRC computed without the sequence number | yes | 5 / 5 | rb_limited: tx_new: rtl 0 model 8888 |
| `BUG_REPLAY_SKIP` | replay starts one entry after the oldest unACKed TLP | yes | 2 / 5 | ber_dllp_loss: tx_new: rtl 0 model 3741 |
| `BUG_PURGE_OFF_BY_ONE` | an ACK purges one replay-buffer entry fewer than it acknowledges | yes | 5 / 5 | rb_limited: tx_new: rtl 0 model 8888 |
| `BUG_TIMER_NO_RESET` | replay timer not reset by an ACK that makes forward progress | yes | 5 / 5 | rb_limited: tx_new: rtl 8815 model 8888 |
| `BUG_NAK_IGNORED` | NAK purges the buffer but never starts a replay | yes | 1 / 5 | ber_dllp_loss: tx_new: rtl 2120 model 3741 |
| `BUG_CREDIT_OFF_BY_ONE` | data-credit gate lets a TLP go out one DW over the limit | yes | 1 / 5 | data_credits: tx_new: rtl 10500 model 9229 |
| `BUG_RX_LCRC_IGNORED` | receiver does not check the LCRC (corrupted TLPs delivered) | yes | 1 / 5 | ber_dllp_loss: tx_new: rtl 5640 model 3741 |
| `BUG_RX_DUP_DELIVER` | receiver delivers duplicate (already received) TLPs | yes | 2 / 5 | ber_dllp_loss: tx_new: rtl 0 model 3741 |
