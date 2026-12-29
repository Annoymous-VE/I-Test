const form = document.getElementById("search-form");
const industrySelect = document.getElementById("industry");
const targetCountInput = document.getElementById("target_count");
const employeeMinInput = document.getElementById("employee_min");
const employeeMaxInput = document.getElementById("employee_max");
const skipExistingInput = document.getElementById("skip_existing");
const searchBtn = document.getElementById("search-btn");
const searchBtnText = document.getElementById("search-btn-text");
const searchSpinner = document.getElementById("search-spinner");
const scoreOnlyBtn = document.getElementById("score-only-btn");
const scoreBtnText = document.getElementById("score-btn-text");
const scoreSpinner = document.getElementById("score-spinner");
const collectContactsBtn = document.getElementById("collect-contacts-btn");
const contactsBtnText = document.getElementById("contacts-btn-text");
const contactsSpinner = document.getElementById("contacts-spinner");
const fullPipelineBtn = document.getElementById("full-pipeline-btn");
const fullBtnText = document.getElementById("full-btn-text");
const fullSpinner = document.getElementById("full-spinner");
const statusBox = document.getElementById("status");

// Country multi-select elements
const countriesMultiselect = document.getElementById("countries-multiselect");
const countriesTrigger = document.getElementById("countries-trigger");
const countriesDropdown = document.getElementById("countries-dropdown");
const countriesSearchInput = document.getElementById("countries-search");
const countriesListEl = document.getElementById("countries-list");
const selectedChipsEl = document.getElementById("selected-chips");
const selectedCountriesCountEl = document.getElementById("selected-countries-count");
const countriesDefaultsBtn = document.getElementById("countries-defaults-btn");
const countriesClearBtn = document.getElementById("countries-clear-btn");

const tabLatest = document.getElementById("tab-latest");
const tabSheet = document.getElementById("tab-sheet");
const tabScored = document.getElementById("tab-scored");
const refreshSheetBtn = document.getElementById("refresh-sheet-btn");
const companySearchInput = document.getElementById("company-search");
const industryFilterSelect = document.getElementById("industry-filter");
const latestCountEl = document.getElementById("latest-count");
const sheetCountEl = document.getElementById("sheet-count");
const scoredCountEl = document.getElementById("scored-count");
const statLatestEl = document.getElementById("stat-latest");
const statSheetEl = document.getElementById("stat-sheet");
const statScoredEl = document.getElementById("stat-scored");
const resultsHead = document.getElementById("results-head");
const resultsBody = document.getElementById("results-body");

let latestResults = [];
let sheetResults = [];
let scoredResults = [];
let activeTab = "latest";

let countriesCatalog = [];
let defaultCountries = ["United States", "Germany", "Australia"];
let selectedCountries = [...defaultCountries];

function showStatus(message, type = "info") {
  statusBox.textContent = message;
  statusBox.className = `status ${type}`;
}

function clearStatus() {
  statusBox.textContent = "";
  statusBox.className = "status hidden";
}

function setPipelineLoading(mode) {
  const busy = Boolean(mode);
  searchBtn.disabled = busy;
  scoreOnlyBtn.disabled = busy;
  collectContactsBtn.disabled = busy;
  fullPipelineBtn.disabled = busy;

  searchBtnText.textContent = mode === "search" ? "Searching..." : "Start Search";
  searchSpinner.classList.toggle("hidden", mode !== "search");

  scoreBtnText.textContent = mode === "score" ? "Scoring..." : "Run Only Scoring";
  scoreSpinner.classList.toggle("hidden", mode !== "score");

  contactsBtnText.textContent = mode === "contacts" ? "Collecting Contacts..." : "Collect Contacts";
  contactsSpinner.classList.toggle("hidden", mode !== "contacts");

  fullBtnText.textContent = mode === "full" ? "Running Full Pipeline..." : "Run Full Pipeline";
  fullSpinner.classList.toggle("hidden", mode !== "full");
}

function formatSource(company) {
  if (company.source) {
    return { label: company.source, isSaved: false };
  }
  if (Array.isArray(company.source_urls) && company.source_urls.length > 0) {
    return { label: `${company.source_urls.length} source(s)`, isSaved: false };
  }
  if (typeof company.source_urls === "string" && company.source_urls.trim()) {
    return { label: "saved", isSaved: true };
  }
  return { label: "-", isSaved: false };
}

function createTextCell(text, className = "") {
  const td = document.createElement("td");
  td.textContent = text || "-";
  if (className) {
    td.className = className;
    if (text) {
      td.title = text;
    }
  }
  return td;
}

function createBadgeCell(text, className) {
  const td = document.createElement("td");
  if (!text || text === "-") {
    td.textContent = "-";
    return td;
  }
  const badge = document.createElement("span");
  badge.className = className;
  badge.textContent = text;
  td.appendChild(badge);
  return td;
}

function createWebsiteCell(website, domain) {
  const td = document.createElement("td");
  const label = domain || website || "-";
  if (website && (website.startsWith("http://") || website.startsWith("https://"))) {
    const link = document.createElement("a");
    link.href = website;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = label;
    td.appendChild(link);
  } else {
    td.textContent = label;
  }
  return td;
}

function updateIndustryFilterOptions(rows) {
  const previousValue = industryFilterSelect.value;
  const uniqueIndustries = Array.from(
    new Set(
      (rows || [])
        .map((c) => (c.industry || "").trim())
        .filter(Boolean)
    )
  ).sort((a, b) => a.localeCompare(b));

  industryFilterSelect.innerHTML = "";
  const allOption = document.createElement("option");
  allOption.value = "";
  allOption.textContent = "All Industries";
  industryFilterSelect.appendChild(allOption);

  uniqueIndustries.forEach((industry) => {
    const option = document.createElement("option");
    option.value = industry;
    option.textContent = industry;
    industryFilterSelect.appendChild(option);
  });

  // Preserve the user's selected industry if it still exists in the current dataset.
  if (uniqueIndustries.includes(previousValue)) {
    industryFilterSelect.value = previousValue;
  } else {
    industryFilterSelect.value = "";
  }
}

function getFilteredRows(rows) {
  const nameQuery = companySearchInput.value.trim().toLowerCase();
  const selectedIndustry = industryFilterSelect.value.trim().toLowerCase();

  return rows.filter((c) => {
    const companyName = (c.company_name || "").toLowerCase();
    const industry = (c.industry || "").trim().toLowerCase();

    if (nameQuery && !companyName.includes(nameQuery)) {
      return false;
    }
    if (selectedIndustry && industry !== selectedIndustry) {
      return false;
    }
    return true;
  });
}

const DISCOVERY_HEADERS = [
  "#", "Company", "Website", "Country", "City", "Industry",
  "Type", "Founded", "Employees", "Source", "Description",
];

const SCORED_HEADERS = [
  "#", "Company", "Domain", "Score (0-17)", "Tier", "Exec", "Intent",
  "Ind", "Remote", "Trigger", "Repost", "Conf", "Jobs (60d/7d)", "Funding", "Decision Makers", "Summary",
];

function renderHeaders(headers) {
  resultsHead.innerHTML = "";
  const tr = document.createElement("tr");
  headers.forEach((h) => {
    const th = document.createElement("th");
    th.textContent = h;
    tr.appendChild(th);
  });
  resultsHead.appendChild(tr);
}

function renderScoredTable(rows, emptyMessage) {
  renderHeaders(SCORED_HEADERS);
  resultsBody.innerHTML = "";
  const visibleRows = getFilteredRows(rows || []);

  if (visibleRows.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = SCORED_HEADERS.length;
    td.className = "empty-cell";
    td.textContent = rows && rows.length > 0 ? "No scored companies match your filter." : emptyMessage;
    tr.appendChild(td);
    resultsBody.appendChild(tr);
    return;
  }

  visibleRows.forEach((lead, index) => {
    const tr = document.createElement("tr");
    tr.appendChild(createTextCell(String(index + 1), "row-num"));
    tr.appendChild(createTextCell(lead.company_name, "company-name"));
    tr.appendChild(createWebsiteCell(lead.website, lead.domain));
    tr.appendChild(createBadgeCell(`${lead.total_score}/17`, "emp-badge"));

    const tierVal = (lead.tier || "low").toLowerCase();
    tr.appendChild(createBadgeCell(tierVal, `tier-badge tier-${tierVal}`));

    tr.appendChild(createTextCell(lead.execution_signal));
    tr.appendChild(createTextCell(lead.hiring_intent));
    tr.appendChild(createTextCell(lead.industry_fit));
    tr.appendChild(createTextCell(lead.remote_readiness));
    tr.appendChild(createTextCell(lead.buying_trigger));
    tr.appendChild(createTextCell(lead.repost_bonus));
    tr.appendChild(createTextCell(lead.enrichment_confidence));
    tr.appendChild(createTextCell(`${lead.jobs_60d_count || 0}/${lead.jobs_7d_count || 0}`));

    const fundingText = lead.total_raised_display
      ? `${lead.total_raised_display} (${lead.latest_round_type || lead.funding_status})`
      : (lead.funding_status || "-");
    tr.appendChild(createTextCell(fundingText));
    const contactParts = [lead.decision_makers, lead.decision_maker_emails, lead.decision_maker_phones].filter(Boolean);
    const contactsText = contactParts.length ? contactParts.join(" | ") : "-";
    tr.appendChild(createTextCell(contactsText, "desc-cell"));
    tr.appendChild(createTextCell(lead.score_summary, "desc-cell"));
    resultsBody.appendChild(tr);
  });
}

function renderTable(rows, emptyMessage) {
  renderHeaders(DISCOVERY_HEADERS);
  resultsBody.innerHTML = "";
  const visibleRows = getFilteredRows(rows || []);

  if (visibleRows.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 11;
    td.className = "empty-cell";
    td.textContent = rows && rows.length > 0 ? "No companies match your filter." : emptyMessage;
    tr.appendChild(td);
    resultsBody.appendChild(tr);
    return;
  }

  visibleRows.forEach((company, index) => {
    const tr = document.createElement("tr");
    tr.appendChild(createTextCell(String(index + 1), "row-num"));
    tr.appendChild(createTextCell(company.company_name, "company-name"));
    tr.appendChild(createWebsiteCell(company.website, company.domain));
    tr.appendChild(createTextCell(company.country));
    tr.appendChild(createTextCell(company.city));
    tr.appendChild(createTextCell(company.industry));
    tr.appendChild(createTextCell(company.company_type));

    const hasFounded =
      company.founded_year !== null &&
      company.founded_year !== undefined &&
      company.founded_year !== "";
    tr.appendChild(createTextCell(hasFounded ? String(company.founded_year) : "-"));

    const hasEmp =
      company.employee_count !== null &&
      company.employee_count !== undefined &&
      company.employee_count !== "";
    tr.appendChild(createBadgeCell(hasEmp ? String(company.employee_count) : "-", "emp-badge"));

    const sourceInfo = formatSource(company);
    const sourceClass = sourceInfo.isSaved ? "source-badge source-saved" : "source-badge";
    tr.appendChild(createBadgeCell(sourceInfo.label, sourceClass));

    tr.appendChild(createTextCell(company.company_description, "desc-cell"));
    resultsBody.appendChild(tr);
  });
}

function updateActiveView() {
  latestCountEl.textContent = String(latestResults.length);
  sheetCountEl.textContent = String(sheetResults.length);
  scoredCountEl.textContent = String(scoredResults.length);
  statLatestEl.textContent = String(latestResults.length);
  statSheetEl.textContent = String(sheetResults.length);
  statScoredEl.textContent = String(scoredResults.length);

  tabLatest.classList.toggle("active", activeTab === "latest");
  tabSheet.classList.toggle("active", activeTab === "sheet");
  tabScored.classList.toggle("active", activeTab === "scored");

  if (activeTab === "latest") {
    const filterSource = latestResults.length > 0 ? latestResults : sheetResults;
    updateIndustryFilterOptions(filterSource);
    renderTable(latestResults, "No search results yet. Fill the inputs above and click Start Search.");
  } else if (activeTab === "sheet") {
    updateIndustryFilterOptions(sheetResults);
    renderTable(sheetResults, "No saved companies found in outputs/companies.csv yet.");
  } else {
    updateIndustryFilterOptions(scoredResults);
    renderScoredTable(scoredResults, "No scored companies in outputs/scored.csv yet. Click Run Only Scoring or Run Full Pipeline.");
  }
}

function setDropdownOpen(isOpen) {
  countriesMultiselect.classList.toggle("open", isOpen);
  countriesDropdown.classList.toggle("hidden", !isOpen);
  countriesTrigger.setAttribute("aria-expanded", String(isOpen));
  if (isOpen) {
    countriesSearchInput.focus();
  }
}

function renderSelectedChips() {
  selectedChipsEl.innerHTML = "";
  selectedCountriesCountEl.textContent = String(selectedCountries.length);

  if (selectedCountries.length === 0) {
    const placeholder = document.createElement("span");
    placeholder.className = "multiselect-placeholder";
    placeholder.textContent = "Select one or more target countries...";
    selectedChipsEl.appendChild(placeholder);
    return;
  }

  selectedCountries.forEach((name) => {
    const chip = document.createElement("span");
    chip.className = "country-chip";
    chip.textContent = name;

    const removeBtn = document.createElement("button");
    removeBtn.type = "button";
    removeBtn.className = "chip-remove";
    removeBtn.setAttribute("aria-label", `Remove ${name}`);
    removeBtn.textContent = "×";
    removeBtn.addEventListener("click", (event) => {
      event.stopPropagation();
      selectedCountries = selectedCountries.filter((item) => item !== name);
      renderSelectedChips();
      renderCountryOptions();
    });

    chip.appendChild(removeBtn);
    selectedChipsEl.appendChild(chip);
  });
}

function toggleCountry(name) {
  if (selectedCountries.includes(name)) {
    selectedCountries = selectedCountries.filter((item) => item !== name);
  } else {
    selectedCountries.push(name);
  }
  renderSelectedChips();
  renderCountryOptions();
}

function renderCountryOptions() {
  countriesListEl.innerHTML = "";
  const query = countriesSearchInput.value.trim().toLowerCase();

  const filtered = countriesCatalog.filter((item) => {
    if (!query) return true;
    const text = `${item.name} ${item.code} ${item.region} ${item.note}`.toLowerCase();
    return text.includes(query);
  });

  if (filtered.length === 0) {
    const empty = document.createElement("div");
    empty.className = "multiselect-empty";
    empty.textContent = "No countries match your search.";
    countriesListEl.appendChild(empty);
    return;
  }

  // Group countries by region so the list is easy to scan.
  const groups = new Map();
  filtered.forEach((item) => {
    if (!groups.has(item.region)) {
      groups.set(item.region, []);
    }
    groups.get(item.region).push(item);
  });

  groups.forEach((items, region) => {
    const title = document.createElement("div");
    title.className = "country-group-title";
    title.textContent = region;
    countriesListEl.appendChild(title);

    items.forEach((item) => {
      const isSelected = selectedCountries.includes(item.name);
      const row = document.createElement("label");
      row.className = isSelected ? "country-option selected" : "country-option";
      row.setAttribute("role", "option");
      row.setAttribute("aria-selected", String(isSelected));

      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = isSelected;
      checkbox.addEventListener("change", () => toggleCountry(item.name));

      const body = document.createElement("div");
      body.className = "country-option-body";

      const top = document.createElement("div");
      top.className = "country-option-top";

      const nameEl = document.createElement("span");
      nameEl.className = "country-option-name";
      nameEl.textContent = item.name;

      const codeEl = document.createElement("span");
      codeEl.className = "country-code-pill";
      codeEl.textContent = item.code;

      top.appendChild(nameEl);
      top.appendChild(codeEl);

      const noteEl = document.createElement("span");
      noteEl.className = "country-option-note";
      noteEl.textContent = item.note;

      body.appendChild(top);
      body.appendChild(noteEl);
      row.appendChild(checkbox);
      row.appendChild(body);
      countriesListEl.appendChild(row);
    });
  });
}

async function loadOptions() {
  try {
    const res = await fetch("/api/options");
    if (!res.ok) return;
    const data = await res.json();

    industrySelect.innerHTML = "";
    const grouped = new Map();
    data.industries.forEach((item) => {
      const groupName = item.group || "Industries";
      if (!grouped.has(groupName)) grouped.set(groupName, []);
      grouped.get(groupName).push(item);
    });
    grouped.forEach((items, groupName) => {
      const optgroup = document.createElement("optgroup");
      optgroup.label = groupName;
      items.forEach((item) => {
        const option = document.createElement("option");
        option.value = item.key;
        option.textContent = item.label;
        optgroup.appendChild(option);
      });
      industrySelect.appendChild(optgroup);
    });

    if (Array.isArray(data.countries) && data.countries.length > 0) {
      countriesCatalog = data.countries;
    }

    if (data.defaults) {
      industrySelect.value = data.defaults.industry;
      defaultCountries = [...data.defaults.countries];
      selectedCountries = [...defaultCountries];
      targetCountInput.value = String(data.defaults.target_count);
      employeeMinInput.value = String(data.defaults.employee_min);
      employeeMaxInput.value = String(data.defaults.employee_max);
      skipExistingInput.checked = Boolean(data.defaults.skip_existing);
    }

    renderSelectedChips();
    renderCountryOptions();
  } catch {
    renderSelectedChips();
  }
}

async function loadSavedSheet() {
  try {
    const [compRes, scoredRes] = await Promise.all([
      fetch("/api/companies"),
      fetch("/api/scored-leads"),
    ]);
    if (compRes.ok) {
      const compData = await compRes.json();
      sheetResults = compData.companies || [];
    }
    if (scoredRes.ok) {
      const scoredData = await scoredRes.json();
      scoredResults = scoredData.leads || [];
    }
    updateActiveView();
  } catch {
    showStatus("Could not load saved sheet from backend.", "error");
  }
}

function buildSearchPayload() {
  const countries = [...selectedCountries];
  const payload = {
    industry: industrySelect.value,
    countries,
    target_count: Number(targetCountInput.value),
    employee_min: Number(employeeMinInput.value),
    employee_max: Number(employeeMaxInput.value),
    skip_existing: skipExistingInput.checked,
  };
  if (countries.length === 0) {
    showStatus("Please select at least one target country.", "error");
    return null;
  }
  if (payload.employee_min > payload.employee_max) {
    showStatus("Min Employees cannot be greater than Max Employees.", "error");
    return null;
  }
  return payload;
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  clearStatus();

  const payload = buildSearchPayload();
  if (!payload) return;

  setPipelineLoading("search");
  showStatus("Running search pipeline... This may take a minute.", "info");

  try {
    const res = await fetch("/api/search", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });

    const data = await res.json();
    if (!res.ok) {
      showStatus(data.detail || "Search failed.", "error");
      return;
    }

    latestResults = data.companies || [];
    activeTab = "latest";
    await loadSavedSheet();

    const excessNote = data.excess_count > 0 ? `, ${data.excess_count} excess saved` : "";
    showStatus(
      `Done (run ${data.pipeline_id}): found ${data.total_companies} companies${excessNote}. Saved to ${data.csv_path}.`,
      "success"
    );
  } catch (err) {
    showStatus(`Request failed: ${err.message}`, "error");
  } finally {
    setPipelineLoading(null);
  }
});

scoreOnlyBtn.addEventListener("click", async () => {
  clearStatus();
  setPipelineLoading("score");
  showStatus("Checking for unscored companies on sheet...", "info");

  try {
    const res = await fetch("/api/score-only", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ limit: 0, batch_size: 5 }),
    });

    const data = await res.json();
    if (!res.ok) {
      showStatus(data.detail || "Scoring failed.", "error");
      return;
    }

    if (data.status === "noop" || data.total_scored === 0) {
      showStatus(data.message || "All companies on the sheet are already scored. Nothing to run.", "info");
      return;
    }

    activeTab = "scored";
    await loadSavedSheet();
    showStatus(
      `Scored ${data.total_scored} remaining companies (skipped ${data.already_scored_count} already scored). Saved to ${data.scored_csv}.`,
      "success"
    );
  } catch (err) {
    showStatus(`Request failed: ${err.message}`, "error");
  } finally {
    setPipelineLoading(null);
  }
});

collectContactsBtn.addEventListener("click", async () => {
  clearStatus();
  setPipelineLoading("contacts");
  showStatus("Collecting decision-maker contacts for KEEP-HIGH and KEEP-MEDIUM leads...", "info");

  try {
    const res = await fetch("/api/contacts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        limit: 0,
        max_per_company: 2,
        include_phone: true,
        skip_existing: true,
      }),
    });

    const data = await res.json();
    if (!res.ok) {
      showStatus(data.detail || "Contact collection failed.", "error");
      return;
    }

    if (data.status === "noop" || data.total_companies === 0) {
      showStatus(
        data.message || "All KEEP-HIGH / KEEP-MEDIUM leads already have contacts saved.",
        "info"
      );
      return;
    }

    activeTab = "scored";
    await loadSavedSheet();
    const phoneCount = typeof data.total_phones === "number" ? data.total_phones : 0;
    showStatus(
      `Collected ${data.total_contacts} decision makers (${phoneCount} phones) across ${data.total_companies} KEEP companies. Updated outputs/scored.csv & outputs/scored.xlsx.`,
      "success"
    );
  } catch (err) {
    showStatus(`Request failed: ${err.message}`, "error");
  } finally {
    setPipelineLoading(null);
  }
});

fullPipelineBtn.addEventListener("click", async () => {
  clearStatus();
  const payload = buildSearchPayload();
  if (!payload) return;

  setPipelineLoading("full");
  showStatus("Running full pipeline (Search -> Enrich & Score)... This may take a few minutes.", "info");

  try {
    const res = await fetch("/api/full-pipeline", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });

    const data = await res.json();
    if (!res.ok) {
      showStatus(data.detail || "Full pipeline failed.", "error");
      return;
    }

    latestResults = data.companies || [];
    activeTab = "scored";
    await loadSavedSheet();

    const scoredCount = (data.scoring && data.scoring.total_scored) || 0;
    showStatus(
      `Full pipeline done (run ${data.pipeline_id}): found ${data.total_companies} companies, scored ${scoredCount} leads. Saved to outputs/scored.csv.`,
      "success"
    );
  } catch (err) {
    showStatus(`Request failed: ${err.message}`, "error");
  } finally {
    setPipelineLoading(null);
  }
});

// Country multi-select interactions
countriesTrigger.addEventListener("click", () => {
  const isOpen = !countriesDropdown.classList.contains("hidden");
  setDropdownOpen(!isOpen);
});

countriesTrigger.addEventListener("keydown", (event) => {
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    const isOpen = !countriesDropdown.classList.contains("hidden");
    setDropdownOpen(!isOpen);
  }
});

countriesSearchInput.addEventListener("input", () => {
  renderCountryOptions();
});

countriesDefaultsBtn.addEventListener("click", () => {
  selectedCountries = [...defaultCountries];
  renderSelectedChips();
  renderCountryOptions();
});

countriesClearBtn.addEventListener("click", () => {
  selectedCountries = [];
  renderSelectedChips();
  renderCountryOptions();
});

document.addEventListener("click", (event) => {
  if (!countriesMultiselect.contains(event.target)) {
    setDropdownOpen(false);
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    setDropdownOpen(false);
  }
});

tabLatest.addEventListener("click", () => {
  activeTab = "latest";
  updateActiveView();
});

tabSheet.addEventListener("click", () => {
  activeTab = "sheet";
  updateActiveView();
});

tabScored.addEventListener("click", () => {
  activeTab = "scored";
  updateActiveView();
});

companySearchInput.addEventListener("input", () => {
  // If Latest Search has no results yet, search inside the Saved Sheet automatically.
  if (activeTab === "latest" && latestResults.length === 0 && sheetResults.length > 0 && companySearchInput.value.trim()) {
    activeTab = "sheet";
  }
  updateActiveView();
});

industryFilterSelect.addEventListener("change", () => {
  // If Latest Search has no results yet, filter inside the Saved Sheet automatically.
  if (activeTab === "latest" && latestResults.length === 0 && sheetResults.length > 0 && industryFilterSelect.value) {
    activeTab = "sheet";
  }
  updateActiveView();
});

refreshSheetBtn.addEventListener("click", () => {
  loadSavedSheet();
});

// Load industry options and existing sheet count on startup.
loadOptions();
loadSavedSheet();
