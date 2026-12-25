// Add the address of the current page to the "Nahlásiť chybu" link, so the form on GitHub opens with it. Load it with defer.
// The address changes with the filters, so it is read when the visitor uses the link. Without JavaScript the form opens empty.
for (const link of document.querySelectorAll("a.report")) {
  const fill = () => {
    const form = new URL(link.href);
    form.searchParams.set("stranka", location.href);
    link.href = form;
  };
  link.addEventListener("pointerdown", fill); // also the middle button
  link.addEventListener("click", fill); // also the keyboard
}
