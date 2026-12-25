document.body.addEventListener("htmx:beforeSwap", (event) => {
  const { target, xhr } = event.detail;
  if (target.id === "study-questionnaire" &&
      [409, 422].includes(xhr.status) &&
      xhr.getResponseHeader("Content-Type")?.startsWith("text/html")) {
    event.detail.shouldSwap = true;
    event.detail.isError = false;
  }
});

document.body.addEventListener("htmx:afterSettle", (event) => {
  if (event.detail.target.id === "study-questionnaire") {
    document.querySelector("[data-study-error], [data-study-result]")?.focus();
  }
});
