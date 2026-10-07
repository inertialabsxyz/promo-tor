/* The script of the promo-tor console. It is the only one, and it has no build step.

   A form with the `data-progress` attribute starts a request that waits for promo-kit, which
   can take up to two minutes. After the first submit, this script shows the text of that form
   (the element with `data-progress-text`) and disables the submit button of each such form on
   the page. Thus a second press cannot send a second request.

   Without this script the forms work as before: the text stays hidden and the buttons stay
   active. This script only shows and disables. It sends no request and reads no value. */

(function () {
  "use strict";

  var forms = Array.prototype.slice.call(document.querySelectorAll("form[data-progress]"));
  var inProgress = false;

  function each(form, selector, change) {
    Array.prototype.forEach.call(form.querySelectorAll(selector), change);
  }

  function setButtons(disabled) {
    forms.forEach(function (form) {
      each(form, "button[type=submit]", function (button) {
        button.disabled = disabled;
      });
    });
  }

  forms.forEach(function (form) {
    form.addEventListener("submit", function (event) {
      // The Enter key can submit a form although its button is disabled.
      if (inProgress) {
        event.preventDefault();
        return;
      }
      inProgress = true;
      each(form, "[data-progress-text]", function (text) {
        text.hidden = false;
      });
      setButtons(true);
    });
  });

  // The browser can show a page again from its memory, for example after the back button.
  // Then the forms must be usable again. This event also occurs on each usual page load.
  window.addEventListener("pageshow", function () {
    inProgress = false;
    forms.forEach(function (form) {
      each(form, "[data-progress-text]", function (text) {
        text.hidden = true;
      });
    });
    setButtons(false);
  });
})();
