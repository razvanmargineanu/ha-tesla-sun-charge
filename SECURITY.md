# Security

Please report security issues privately through GitHub's **Report a vulnerability** button
(Security tab) instead of opening a public issue.

Design notes:
- The integration stores no credentials. Car access goes through Home Assistant's Tesla Fleet
  integration; inverter and wallbox data through their own integrations.
- It only calls `switch.turn_on/turn_off` and `number.set_value` on the car entities you added,
  only while **Control cars** is on, rate-limited, and never above the configured max current.
- Diagnostics redact VINs.
