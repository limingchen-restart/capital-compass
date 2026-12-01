(() => {
  let revision = 0;
  let loaded = false;
  const today = () => {
    const now = new Date();
    return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
  };
  const empty = () => ({
    profile: null, accounts: [], assets: [], liabilities: [],
    lots: [], transactions: [], goals: [], as_of: today(), provenance: "manual",
  });
  async function action(operation) {
    status("finance-status");
    try { await operation(); }
    catch (error) { status("finance-status", error.message, true); }
  }
  async function reload() {
    const result = await api("/api/finance/records");
    revision = result.revision;
    $("finance-records").value = JSON.stringify(result.data || empty(), null, 2);
    $("finance-confirm").checked = false;
    $("finance-import-date").value = result.data?.as_of || today();
    loaded = true;
    status("finance-status", `Loaded financial records (revision ${revision}).`);
  }
  function formatted(container, title, value) {
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = title;
    const pre = document.createElement("pre");
    pre.textContent = JSON.stringify(value, null, 2);
    details.append(summary, pre);
    container.append(details);
  }
  $("open-finance").onclick = () => {
    $("finance-dialog").showModal();
    action(async () => {
      await reload();
      const config = await api("/api/finance/monitor");
      $("finance-monitor-enabled").checked = config.enabled;
      $("finance-monitor-interval").value = config.interval_minutes;
      $("finance-monitor-portfolio").checked = config.portfolio_review;
      $("finance-watchlist").value = JSON.stringify(config.watchlist, null, 2);
    });
  };
  $("close-finance").onclick = () => $("finance-dialog").close();
  $("finance-reload").onclick = () => action(reload);
  $("finance-schema").onclick = () => action(async () => {
    $("finance-schema-output").textContent = JSON.stringify(await api("/api/finance/schema"), null, 2);
    $("finance-schema-output").hidden = false;
  });
  $("finance-save").onclick = () => action(async () => {
    if (!loaded) throw new Error("Reload financial records before saving.");
    if (!$("finance-confirm").checked) throw new Error("Verify and confirm your records before saving.");
    const result = await api("/api/finance/records", {
      method: "PUT",
      body: JSON.stringify({ records: JSON.parse($("finance-records").value), revision, confirmed: true }),
    });
    revision = result.revision;
    $("finance-confirm").checked = false;
    status("finance-status", `Confirmed snapshot saved (revision ${revision}).`);
  });
  $("finance-records").oninput = () => { $("finance-confirm").checked = false; };
  $("finance-csv").onchange = () => { $("finance-import-confirm").checked = false; };
  $("finance-import").onclick = () => action(async () => {
    const file = $("finance-csv").files[0];
    if (!loaded || !file || !$("finance-import-confirm").checked) {
      throw new Error("Load records, select a CSV and confirm replacement of all lots.");
    }
    if (file.size > 1000000) throw new Error("CSV must be at most 1 MB.");
    await api("/api/finance/import/lots", {
      method: "POST", body: JSON.stringify({
        csv: await file.text(), revision, as_of: $("finance-import-date").value, confirmed: true,
      }),
    });
    await reload();
    $("finance-import-confirm").checked = false;
    status("finance-status", "CSV imported. All manual lots were replaced; other records were preserved.");
  });
  $("finance-analyze").onclick = () => action(async () => {
    const result = await api("/api/finance/portfolio");
    const dashboard = $("finance-dashboard");
    dashboard.replaceChildren();
    const summary = document.createElement("p");
    summary.textContent = `Portfolio: ${result.portfolio_value} ${result.currency} | Net worth: ${result.net_worth} ${result.currency} | Snapshot: ${result.as_of}`;
    dashboard.append(summary);
    const table = document.createElement("table");
    const header = document.createElement("tr");
    for (const text of ["Symbol", "Quantity", "Market value", "Allocation", "Unrealized gain", "Price as of"]) {
      const cell = document.createElement("th");
      cell.scope = "col"; cell.textContent = text; header.append(cell);
    }
    const head = document.createElement("thead"); head.append(header); table.append(head);
    const body = document.createElement("tbody");
    for (const position of result.positions) {
      const row = document.createElement("tr");
      for (const value of [position.symbol, position.quantity, position.market_value,
        `${(Number(position.allocation) * 100).toFixed(2)}%`, position.unrealized_gain ?? "Unknown", position.price_as_of]) {
        const cell = document.createElement("td"); cell.textContent = value; row.append(cell);
      }
      body.append(row);
    }
    table.append(body); dashboard.append(table);
    formatted(dashboard, "Calculations, cash, provenance and limitations", result);
    status("finance-status", "Portfolio analysis completed. Verify dated prices and limitations.");
  });
  $("finance-monitor-save").onclick = () => action(async () => {
    await api("/api/finance/monitor", {
      method: "PUT", body: JSON.stringify({
        enabled: $("finance-monitor-enabled").checked,
        interval_minutes: Number($("finance-monitor-interval").value),
        portfolio_review: $("finance-monitor-portfolio").checked,
        watchlist: JSON.parse($("finance-watchlist").value),
      }),
    });
    status("finance-status", "Monitoring settings saved. Scheduling runs only while the local server is running.");
  });
  $("finance-monitor-run").onclick = () => action(async () => {
    const result = await api("/api/finance/monitor/run", { method: "POST" });
    formatted($("finance-journal"), `Monitoring: ${result.status}`, result);
    status("finance-status", `Monitoring ${result.status}; ${result.errors.length} error(s). See the journal.`, result.errors.length > 0);
  });
  $("finance-journal-load").onclick = () => action(async () => {
    const result = await api("/api/finance/journal");
    const journal = $("finance-journal"); journal.replaceChildren();
    for (const [kind, records] of Object.entries(result)) {
      for (const record of records) formatted(journal, `${kind} | ${record.created_at} | ${record.id}`, record.data);
    }
    if (!journal.childElementCount) journal.textContent = "No saved recommendations or monitoring reports yet.";
  });
  $("finance-outcome-save").onclick = () => action(async () => {
    await api("/api/finance/journal/outcomes", {
      method: "POST", body: JSON.stringify({
        recommendation_id: $("finance-outcome-id").value,
        observed_at: $("finance-outcome-date").value,
        outcome: $("finance-outcome-text").value,
      }),
    });
    status("finance-status", "Outcome saved separately. Original recommendation and evidence are unchanged.");
  });
})();
