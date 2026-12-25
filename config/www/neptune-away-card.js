
class NeptuneAwayCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._busy = false;
    this._error = "";
  }

  setConfig(config) {
    this.config = {
      name: "Neptune Away Mode",
      ...config
    };
    this.render();
  }

  set hass(hass) {
    this._hass = hass;
    this.render();
  }

  getCardSize() {
    return 2;
  }

  getEntity(id) {
    return this._hass?.states[id];
  }

  escape(value) {
    return String(value ?? "").replace(
      /[&<>"']/g,
      c => ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;"
      })[c]
    );
  }

  getStatus() {
    const subscription = this.getEntity(
      "sensor.neptune_subscription"
    );

    const control = this.getEntity(
      "switch.neptune_away_mode"
    );

    const attributes = subscription?.attributes || {};

    const valid =
      !!subscription &&
      !["unknown", "unavailable", ""].includes(
        subscription.state
      ) &&
      typeof attributes.away_active === "boolean";

    const active = valid
      ? attributes.away_active
      : null;

    const eligibility = attributes.eligibility;

    const rule = active === null
      ? null
      : active
        ? eligibility?.away_off
        : eligibility?.away_on;

    const allowed =
      valid &&
      rule?.allowed === true &&
      control?.state === (active ? "on" : "off");

    return {
      active,
      valid,
      allowed,
      reason: !valid
        ? "Neptune service status unavailable."
        : rule?.reason ||
          "Plan change is not currently permitted.",
      nextChange: eligibility?.next_change_at
    };
  }

  async toggle() {
    const status = this.getStatus();

    if (!status.allowed || this._busy) return;

    this._busy = true;
    this._error = "";
    this.render();

    try {
      await this._hass.callService(
        "switch",
        status.active ? "turn_off" : "turn_on",
        {
          entity_id: "switch.neptune_away_mode"
        }
      );
    } catch (error) {
      this._error =
        "Plan change request failed. Check service status.";
    } finally {
      this._busy = false;
      this.render();
    }
  }

  render() {
    if (!this.config || !this._hass) return;

    const {
      active,
      valid,
      allowed,
      reason,
      nextChange
    } = this.getStatus();

    const download = this.getEntity(
      "sensor.neptune_download_speed"
    )?.state;

    const upload = this.getEntity(
      "sensor.neptune_upload_speed"
    )?.state;

    const cost = this.getEntity(
      "sensor.neptune_monthly_cost"
    )?.state;

    const numeric = value =>
      value != null &&
      value !== "" &&
      Number.isFinite(Number(value));

    const speedText =
      numeric(download) && numeric(upload)
        ? `${Number(download)}/${Number(upload)} Mbps`
        : "Speed unavailable";

    const costText = numeric(cost)
      ? `$${Number(cost)}/month`
      : "Cost unavailable";

    const nextDate =
      typeof nextChange === "number" &&
      nextChange > 0
        ? new Date(nextChange * 1000)
            .toLocaleString("en-AU", {
              timeZone:
                this._hass.config?.time_zone ||
                "Australia/Melbourne",
              weekday: "short",
              day: "numeric",
              month: "short",
              hour: "numeric",
              minute: "2-digit"
            })
        : "";

    const subtitle = valid
      ? `${active ? "On" : "Off"} · ${speedText} · ${costText}`
      : "Status unavailable";

    this.shadowRoot.innerHTML = `
      <style>
        ha-card {
          padding: 16px;
        }

        .main {
          display: flex;
          align-items: center;
          gap: 12px;
        }

        .icon {
          display: flex;
          align-items: center;
          justify-content: center;
          width: 46px;
          height: 46px;
          flex-shrink: 0;
          border-radius: 50%;
          color: var(--secondary-text-color);
          background: rgba(128,128,128,0.12);
        }

        .icon.active {
          color: #26934c;
          background: rgba(38,147,76,0.14);
        }

        .details {
          flex: 1;
          min-width: 0;
        }

        .name {
          font-size: 15px;
          font-weight: 500;
          color: var(--primary-text-color);
        }

        .subtitle {
          font-size: 12px;
          margin-top: 4px;
          color: var(--secondary-text-color);
        }

        .toggle {
          position: relative;
          width: 46px;
          height: 28px;
          flex-shrink: 0;
          border: 0;
          border-radius: 14px;
          background: #9ca3af;
          cursor: pointer;
          padding: 0;
          transition: background 0.2s;
        }

        .toggle.on {
          background: #26934c;
        }

        .toggle:disabled {
          background: #9ca3af;
          opacity: 0.45;
          cursor: not-allowed;
        }

        .thumb {
          position: absolute;
          top: 3px;
          left: 3px;
          width: 22px;
          height: 22px;
          background: white;
          border-radius: 50%;
          transition: transform 0.2s;
          box-shadow: 0 1px 3px rgba(0,0,0,0.2);
        }

        .on .thumb {
          transform: translateX(18px);
        }

        .unknown .thumb {
          visibility: hidden;
        }

        .message {
          display: flex;
          align-items: flex-start;
          gap: 10px;
          margin-top: 12px;
          padding-top: 12px;
          border-top: 1px solid
            var(--divider-color, #ddd);
          font-size: 13px;
          color: var(--secondary-text-color);
        }

        .message ha-icon {
          --mdc-icon-size: 18px;
          flex-shrink: 0;
        }

        .next {
          font-size: 12px;
          margin-top: 4px;
        }

        .error {
          color: var(--error-color, #db4437);
        }
      </style>

      <ha-card>
        <div class="main">
          <div class="icon ${active ? "active" : ""}">
            <ha-icon icon="mdi:home-export-outline">
            </ha-icon>
          </div>

          <div class="details">
            <div class="name">
              ${this.escape(this.config.name)}
            </div>
            <div class="subtitle">
              ${this.escape(subtitle)}
            </div>
          </div>

          <button
            class="toggle
              ${active ? "on" : ""}
              ${!valid ? "unknown" : ""}"
            role="switch"
            aria-label="Away Mode"
            aria-checked="${active === true}"
            ${!allowed || this._busy ? "disabled" : ""}
          >
            <span class="thumb"></span>
          </button>
        </div>

        ${this._busy ? `
          <div class="message">
            <ha-icon icon="mdi:sync"></ha-icon>
            Submitting plan change...
          </div>
        ` : !allowed ? `
          <div class="message">
            <ha-icon icon="mdi:${valid
              ? "lock-outline"
              : "alert-circle-outline"}">
            </ha-icon>
            <div>
              ${this.escape(reason)}
              ${valid && nextDate ? `
                <div class="next">
                  Next change:
                  ${this.escape(nextDate)}
                </div>
              ` : ""}
            </div>
          </div>
        ` : ""}

        ${this._error ? `
          <div class="message error">
            ${this.escape(this._error)}
          </div>
        ` : ""}
      </ha-card>
    `;

    this.shadowRoot
      .querySelector(".toggle")
      ?.addEventListener("click", () => this.toggle());
  }
}

if (!customElements.get("neptune-away-card")) {
  customElements.define(
    "neptune-away-card",
    NeptuneAwayCard
  );
}

window.customCards = window.customCards || [];

window.customCards.push({
  type: "neptune-away-card",
  name: "Neptune Away Mode",
  description: "Neptune internet plan control and status"
});
