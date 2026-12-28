//// Neoffice — added file (no upstream equivalent). The card, in Stripe's own fields: what is typed goes from this browser to
//// Stripe. The page learns only whether it went through, and the return page asks Stripe again on the server.
//// The page of a card to keep (card.html) runs this script too: `settings.keeps`, and nothing is paid.
(function () {
  // https://docs.stripe.com/payments/payment-element#errors
  const TOLD_IN_THE_FIELDS = [
    "generic_decline",
    "insufficient_funds",
    "incorrect_zip",
    "incorrect_cvc",
    "invalid_cvc",
    "invalid_expiry_month",
    "invalid_expiry_year",
    "expired_card",
    "fraudulent",
    "lost_card",
    "stolen_card",
    "card_velocity_exceeded",
  ];
  const hold = document.getElementById("npay-hold");
  if (hold) {
    const until = Date.now() + Number(hold.dataset.seconds) * 1000;
    const two = (n) => String(n).padStart(2, "0");
    const draw = () => {
      const left = Math.max(0, Math.round((until - Date.now()) / 1000));
      const [hours, minutes] = [
        Math.floor(left / 3600),
        Math.floor(left / 60) % 60,
      ];
      hold.textContent = `${hours ? `${hours}:` : ""}${two(minutes)}:${two(
        left % 60
      )}`;
      // At zero the time is given back: the page is asked again, and says so
      if (!left) window.location.reload();
      else setTimeout(draw, 1000);
    };
    draw();
  }

  const form = document.getElementById("npay-form");
  if (!form) return;
  // Back from the return page, the browser shows this one as it was left, « Paying... » and the card still in it: it is asked again,
  // and a payment that is done leads to its own page
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) window.location.reload();
  });
  const settings = JSON.parse(form.dataset.stripe);
  const button = document.getElementById("npay-submit");
  const error = document.getElementById("npay-error");
  const label = button.textContent;

  const say = (text) => {
    error.textContent = text || "";
    error.hidden = !text;
  };
  let paying = false;
  const set_busy = (busy) => {
    paying = button.disabled = busy;
    button.textContent = busy ? settings.messages.paying : label;
  };
  if (!window.Stripe) return say(settings.messages.unreachable);

  // The fields are drawn by Stripe in its own frame, which no sheet of ours reaches: it takes the colours of the page from here
  const page = getComputedStyle(document.querySelector(".npay"));
  const token = (name, fallback) =>
    page.getPropertyValue(name).trim() || fallback;
  const ink = token("--nb-ink", "#141414");
  const sand = token("--nb-sand", "#e8ddd0");
  const muted = token("--nb-muted", "#6b6156");
  const stripe = window.Stripe(settings.publishable_key);
  const elements = stripe.elements({
    clientSecret: settings.client_secret,
    locale: settings.locale,
    appearance: {
      theme: "stripe",
      variables: {
        colorPrimary: ink,
        colorText: ink,
        colorTextSecondary: muted,
        colorDanger: token("--nb-danger", "#c2410c"),
        colorBackground: "#ffffff",
        fontFamily: "Karla, system-ui, -apple-system, 'Segoe UI', sans-serif",
        fontSizeBase: "16px",
        borderRadius: token("--nb-radius-sm", "10px"),
      },
      rules: {
        ".Input": { border: `1px solid ${sand}`, boxShadow: "none" },
        ".Input:focus": { border: `1px solid ${ink}`, boxShadow: "none" },
        ".Label": { color: muted, fontWeight: "600" },
        ".AccordionItem": { border: `1px solid ${sand}`, boxShadow: "none" },
      },
    },
  });
  // The card alone is its fields. With TWINT beside it, one line each, closed: side by side, a phone has room for the card only,
  // and TWINT is an icon with an arrow that whoever has no card does not see
  const lines = {
    type: "accordion",
    defaultCollapsed: true,
    radios: "always",
    spacedAccordionItems: false,
  };
  const fields = elements.create("payment", {
    layout: settings.several_ways ? lines : "tabs",
    // Left to itself, Stripe puts TWINT above the card on one page and under it on the next
    paymentMethodOrder: ["card", "twint"],
    wallets: { link: "never" },
  });
  if (settings.refused) say(settings.messages.failed);
  // « Pay » waits for the way to be chosen: pressed before, Stripe opens the card and marks its empty fields as faults
  if (settings.several_ways)
    fields.on(
      "change",
      (event) => (button.disabled = paying || event.collapsed)
    );
  else fields.on("ready", () => set_busy(false));
  fields.on("loaderror", () => say(settings.messages.unreachable));
  fields.mount("#npay-element");

  // This page may have been open for long: paid at the counter meanwhile, or the time given back, its own address leads elsewhere
  // or it is no page of payment any more (a cart emptied in another tab). A site that does not answer takes no card either
  const nothing_left_to_pay = async () => {
    const page_now = await fetch(window.location.href, {
      redirect: "manual",
      cache: "no-store",
    });
    return !page_now.ok || !(await page_now.text()).includes('id="npay-form"');
  };

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (button.disabled) return;
    say("");
    set_busy(true);
    let answer;
    try {
      // The fields are read first, while the click still counts: a wallet opens its own window only from a click
      answer = await elements.submit();
      if (!answer.error) {
        if (await nothing_left_to_pay()) return window.location.reload();
        answer = await stripe[
          settings.keeps ? "confirmSetup" : "confirmPayment"
        ]({
          elements,
          confirmParams: { return_url: settings.return_url },
          redirect: "if_required",
        });
      }
    } catch (e) {
      answer = { error: {} };
    }
    const refusal = answer.error || {};
    const paid = (
      answer.paymentIntent ||
      refusal.payment_intent ||
      refusal.setup_intent ||
      {}
    ).status;
    if (
      !answer.error ||
      ["succeeded", "processing", "canceled"].includes(paid)
    ) {
      window.location.href = settings.return_url;
      return;
    }
    // A field left unfinished is marked in the fields. Why a bank refuses is written there too, most of the time: what they never
    // say is that nothing was taken. Said until « Pay » is pressed again: a refusal makes the fields report a change of their own.
    const why = answer.error.decline_code || answer.error.code;
    if (TOLD_IN_THE_FIELDS.includes(why)) say(settings.messages.failed);
    else if (answer.error.type !== "validation_error")
      say(answer.error.message || settings.messages.failed);
    set_busy(false);
  });
})();
