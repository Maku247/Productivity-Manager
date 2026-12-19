const STORAGE_KEY = "stillnote-notes-v1";
const COVER_DATABASE_NAME = "stillnote-cover-storage";
const COVER_STORE_NAME = "note-covers";
const MAX_COVER_SIZE_BYTES = 20 * 1024 * 1024;
const MONEY_STORAGE_KEY = "stillnote-money-v1";

const $ = (selector) => document.querySelector(selector);
const noteList = $("#note-list");
const titleInput = $("#note-title");
const bodyEditor = $("#note-body");
let notes = [];
let activeNoteId = null;
let activeCollection = null;
let moneyData = createEmptyMoneyData();
let appDataReady = false;
const coverObjectUrls = new Map();
let coverDatabasePromise;
let saveTimeout;
let toastTimeout;
let dailyCheckResetTimeout;
let editingTransactionId = null;
let notesSaveQueue = Promise.resolve();
let moneySaveQueue = Promise.resolve();
let pendingBrowserImport = null;
let pendingBackupRestore = null;

function createEmptyMoneyData() {
  return {
    transactions: [],
    fixedDeposit: { principal: 0, annualRate: 0, termMonths: 12 },
    netPeriod: "weekly",
    extra: {}
  };
}

function normalizeMoneyData(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)
      || !Array.isArray(value.transactions)) {
    throw new Error("SQLite returned Money data in an unsupported format.");
  }
  const fixedDeposit = value.fixedDeposit;
  if (!fixedDeposit || typeof fixedDeposit !== "object"
      || !Number.isFinite(fixedDeposit.principal) || fixedDeposit.principal < 0
      || !Number.isFinite(fixedDeposit.annualRate) || fixedDeposit.annualRate < 0
      || fixedDeposit.annualRate > 100
      || !Number.isInteger(fixedDeposit.termMonths)
      || fixedDeposit.termMonths < 1 || fixedDeposit.termMonths > 360) {
    throw new Error("SQLite returned invalid fixed-deposit settings.");
  }
  return {
    ...value,
    transactions: value.transactions,
    fixedDeposit: {
      principal: fixedDeposit.principal,
      annualRate: fixedDeposit.annualRate,
      termMonths: fixedDeposit.termMonths
    },
    netPeriod: value.netPeriod === "monthly" ? "monthly" : "weekly",
    extra: value.extra && typeof value.extra === "object" && !Array.isArray(value.extra)
      ? value.extra
      : {}
  };
}

async function persistNotes({ updateStatus = true } = {}) {
  if (!appDataReady) {
    showToast("The local SQLite database is not ready. No note changes were saved.");
    return false;
  }
  const snapshot = structuredClone(notes);
  const operation = notesSaveQueue.catch(() => {}).then(() => localDataRequest("/api/notes", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ notes: snapshot })
  }));
  notesSaveQueue = operation;
  try {
    await operation;
    if (updateStatus) {
      $("#saved-status").innerHTML = '<span class="status-dot"></span>Saved to SQLite';
      $("#edited-label").textContent = "Edited just now";
    }
    return true;
  } catch (error) {
    $("#saved-status").textContent = "Could not save to SQLite";
    showToast(error.message || "Could not save this note to SQLite.");
    console.error("Could not save notes to SQLite.", error);
    return false;
  }
}

async function persistMoneyData() {
  if (!appDataReady) {
    showToast("The local SQLite database is not ready. No Money changes were saved.");
    return false;
  }
  const snapshot = structuredClone(moneyData);
  const operation = moneySaveQueue.catch(() => {}).then(() => localDataRequest("/api/money", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ money: snapshot })
  }));
  moneySaveQueue = operation;
  try {
    $("#money-save-status").textContent = "Saving to SQLite…";
    await operation;
    $("#money-save-status").textContent = "Saved to SQLite";
    return true;
  } catch (error) {
    $("#money-save-status").textContent = "Could not save to SQLite";
    showToast(error.message || "Could not save Money data to SQLite.");
    console.error("Could not save Money data to SQLite.", error);
    return false;
  }
}

function normalizeMoneyCategory(category) {
  return category.trim().replace(/\s+/g, " ");
}

function moneyCategoryKey(category) {
  return normalizeMoneyCategory(category).toLocaleLowerCase();
}

function roundMoneyAmount(amount) {
  return Math.round((amount + Number.EPSILON) * 100) / 100;
}

function formatMoney(amount) {
  return `MYR ${new Intl.NumberFormat(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2
  }).format(amount)}`;
}

function getLocalDateInputValue(date = new Date()) {
  const pad = (value) => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

function getCurrentMonthKey(date = new Date()) {
  return getLocalDateInputValue(date).slice(0, 7);
}

function getLocalDateKey(date = new Date()) {
  const pad = (value) => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

function isDailyCheckCurrent(note) {
  return note.dailyCheckDate === getLocalDateKey();
}

function updateDailyCheckInputs(note) {
  document.querySelectorAll(".daily-check-input").forEach((input) => {
    if (input.dataset.noteId === note.id) input.checked = isDailyCheckCurrent(note);
  });
}

async function setDailyCheck(noteId, checked) {
  const note = notes.find((item) => item.id === noteId);
  if (!note) return;
  const previousDate = note.dailyCheckDate;
  const nextDate = checked ? getLocalDateKey() : undefined;
  if (checked) note.dailyCheckDate = nextDate;
  else delete note.dailyCheckDate;
  updateDailyCheckInputs(note);
  if (!await persistNotes({ updateStatus: false })) {
    if (previousDate === undefined) delete note.dailyCheckDate;
    else note.dailyCheckDate = previousDate;
    updateDailyCheckInputs(note);
  }
}

function refreshDailyChecks() {
  notes.forEach((note) => {
    updateDailyCheckInputs(note);
  });

  clearTimeout(dailyCheckResetTimeout);
  const now = new Date();
  const nextMidnight = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1);
  dailyCheckResetTimeout = setTimeout(refreshDailyChecks, nextMidnight.getTime() - now.getTime() + 25);
}

function createDailyCheckInput(note, className) {
  const input = document.createElement("input");
  input.type = "checkbox";
  input.className = `daily-check-input ${className}`;
  input.dataset.noteId = note.id;
  input.checked = isDailyCheckCurrent(note);
  input.setAttribute("aria-label", `Mark ${note.title || "Untitled note"} checked for today`);
  input.addEventListener("change", () => setDailyCheck(note.id, input.checked));
  return input;
}

function initializeCollectionRanks() {
  const groups = new Map();
  let changed = false;
  notes.forEach((note) => {
    const collection = typeof note.collection === "string" && note.collection.trim()
      ? note.collection.trim()
      : "Personal";
    if (note.collection !== collection) {
      note.collection = collection;
      changed = true;
    }
    if (!groups.has(collection)) groups.set(collection, []);
    groups.get(collection).push(note);
  });

  groups.forEach((group) => {
    const ranks = group.map((note) => note.rank);
    const hasUniqueRanks = ranks.every((rank) => Number.isSafeInteger(rank) && rank > 0)
      && new Set(ranks).size === group.length;
    const ordered = hasUniqueRanks
      ? [...group].sort((a, b) => a.rank - b.rank)
      : [...group].sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
    ordered.forEach((note, index) => {
      const rank = index + 1;
      if (note.rank !== rank) {
        note.rank = rank;
        changed = true;
      }
    });
  });
  return changed;
}

function getNextCollectionRank(collection) {
  return notes.reduce((highest, note) => (
    note.collection === collection && Number.isSafeInteger(note.rank)
      ? Math.max(highest, note.rank)
      : highest
  ), 0) + 1;
}

async function updateNoteRank(noteId, requestedRank) {
  const note = notes.find((item) => item.id === noteId);
  if (!note) return;
  if (!Number.isSafeInteger(requestedRank) || requestedRank < 1) {
    renderList();
    showToast("Enter a whole-number position above zero.");
    return;
  }

  const group = notes
    .filter((item) => item.collection === note.collection)
    .sort((a, b) => a.rank - b.rank);
  const previousRanks = new Map(group.map((item) => [item.id, item.rank]));
  const oldIndex = group.findIndex((item) => item.id === noteId);
  group.splice(oldIndex, 1);
  group.splice(Math.min(requestedRank - 1, group.length), 0, note);
  group.forEach((item, index) => {
    item.rank = index + 1;
  });

  if (group.every((item) => previousRanks.get(item.id) === item.rank)) {
    renderList();
    return;
  }
  if (!await persistNotes({ updateStatus: false })) {
    group.forEach((item) => {
      item.rank = previousRanks.get(item.id);
    });
    renderList();
    return;
  }
  renderList();
  showToast("Note order updated");
}

function openCoverDatabase() {
  if (!window.indexedDB) return Promise.reject(new Error("IndexedDB is not available in this browser."));
  if (!coverDatabasePromise) {
    coverDatabasePromise = new Promise((resolve, reject) => {
      const request = window.indexedDB.open(COVER_DATABASE_NAME, 1);
      request.onupgradeneeded = () => {
        const database = request.result;
        if (!database.objectStoreNames.contains(COVER_STORE_NAME)) {
          database.createObjectStore(COVER_STORE_NAME, { keyPath: "noteId" });
        }
      };
      request.onsuccess = () => {
        const database = request.result;
        database.onversionchange = () => {
          database.close();
          coverDatabasePromise = null;
        };
        resolve(database);
      };
      request.onerror = () => reject(request.error || new Error("Could not open browser image storage."));
      request.onblocked = () => reject(new Error("Browser image storage is blocked by another open page."));
    }).catch((error) => {
      coverDatabasePromise = null;
      throw error;
    });
  }
  return coverDatabasePromise;
}

function runCoverTransaction(mode, operation) {
  return openCoverDatabase().then((database) => new Promise((resolve, reject) => {
    let transaction;
    let result;
    try {
      transaction = database.transaction(COVER_STORE_NAME, mode);
      const request = operation(transaction.objectStore(COVER_STORE_NAME));
      request.onsuccess = () => {
        result = request.result;
      };
      request.onerror = () => reject(request.error || transaction.error || new Error("Browser image storage request failed."));
      transaction.oncomplete = () => resolve(result);
      transaction.onerror = () => reject(transaction.error || new Error("Browser image storage transaction failed."));
      transaction.onabort = () => reject(transaction.error || new Error("Browser image storage transaction was aborted."));
    } catch (error) {
      reject(error);
    }
  }));
}

async function saveCoverRecord(noteId, blob) {
  await localDataRequest("/api/covers", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      noteId,
      mimeType: blob.type || "image/png",
      dataBase64: await blobToBase64(blob)
    })
  });
}

async function deleteCoverRecord(noteId) {
  const query = new URLSearchParams({ noteId });
  await localDataRequest(`/api/covers?${query}`, { method: "DELETE" });
}

function getCoverRecords() {
  return runCoverTransaction("readonly", (store) => store.getAll());
}

function getCoverUrl(note) {
  return coverObjectUrls.get(note.id) || note.cover || null;
}

function setCoverObjectUrl(noteId, blob) {
  const previousUrl = coverObjectUrls.get(noteId);
  const objectUrl = URL.createObjectURL(blob);
  coverObjectUrls.set(noteId, objectUrl);
  if (previousUrl) URL.revokeObjectURL(previousUrl);
  return objectUrl;
}

function revokeCoverObjectUrl(noteId) {
  const objectUrl = coverObjectUrls.get(noteId);
  if (objectUrl) URL.revokeObjectURL(objectUrl);
  coverObjectUrls.delete(noteId);
}

function showCoverStorageError(error, action) {
  console.error(`Could not ${action} note cover.`, error);
  if (error?.name === "QuotaExceededError") {
    showToast("Could not save this cover in the local database. Check free disk space, then try again.");
  } else {
    showToast(`Couldn't ${action} this cover in SQLite.`);
  }
}

function formatRelativeTime(timestamp) {
  const minutes = Math.max(0, Math.floor((Date.now() - timestamp) / 60000));
  if (minutes < 1) return "Just now";
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  if (hours < 48) return "Yesterday";
  return new Intl.DateTimeFormat("en", { month: "short", day: "numeric" }).format(timestamp);
}

function getPlainText(html) {
  const element = document.createElement("div");
  element.innerHTML = html;
  return (element.textContent || "").replace(/\s+/g, " ").trim();
}

function visibleNotes() {
  const query = $("#note-search").value.trim().toLowerCase();
  const collectionOrder = new Map(
    [...document.querySelectorAll("#collection-list .collection-item")]
      .filter((button) => button.dataset.collection)
      .map((button, index) => [button.dataset.collection, index])
  );
  return notes.filter((note) => {
    const matchesQuery = !query || `${note.title} ${note.collection} ${getPlainText(note.body)}`.toLowerCase().includes(query);
    const matchesCollection = !activeCollection || note.collection === activeCollection;
    return matchesQuery && matchesCollection;
  }).sort((a, b) => {
    if (!activeCollection) {
      const aOrder = collectionOrder.get(a.collection) ?? Number.MAX_SAFE_INTEGER;
      const bOrder = collectionOrder.get(b.collection) ?? Number.MAX_SAFE_INTEGER;
      if (aOrder !== bOrder) return aOrder - bOrder;
      const collectionOrderByName = a.collection.localeCompare(b.collection);
      if (collectionOrderByName) return collectionOrderByName;
    }
    return a.rank - b.rank;
  });
}

function renderList() {
  const visible = visibleNotes();
  noteList.innerHTML = "";
  $("#note-count").textContent = visible.length;
  $("#list-empty").hidden = visible.length > 0;
  visible.forEach((note) => {
    const item = document.createElement("div");
    item.className = `note-item${note.id === activeNoteId ? " selected" : ""}`;
    item.setAttribute("role", "listitem");
    item.dataset.noteId = note.id;
    const rankInput = document.createElement("input");
    rankInput.type = "number";
    rankInput.className = "note-rank-input";
    rankInput.min = "1";
    rankInput.max = String(notes.filter((candidate) => candidate.collection === note.collection).length);
    rankInput.step = "1";
    rankInput.value = String(note.rank);
    rankInput.title = `Position in ${note.collection}`;
    rankInput.setAttribute("aria-label", `Position in ${note.collection}`);
    rankInput.addEventListener("change", () => updateNoteRank(note.id, rankInput.valueAsNumber));
    const button = document.createElement("button");
    button.type = "button";
    button.className = "note-item-select";
    button.setAttribute("aria-current", note.id === activeNoteId ? "true" : "false");
    const coverUrl = getCoverUrl(note);
    const cover = document.createElement("span");
    cover.className = "note-item-cover";
    cover.setAttribute("aria-hidden", "true");
    cover.style.backgroundImage = coverUrl
      ? `linear-gradient(128deg, rgba(33, 22, 38, .82), rgba(33, 22, 38, .58)), url("${coverUrl}")`
      : "linear-gradient(128deg, rgba(135, 59, 112, .23), rgba(217, 138, 181, .12), rgba(255, 173, 188, .16))";
    button.append(cover);
    const noteTitle = document.createElement("span");
    noteTitle.className = "note-item-title";
    noteTitle.textContent = note.title || "Untitled note";
    const preview = document.createElement("span");
    preview.className = "note-item-preview";
    preview.textContent = getPlainText(note.body) || "No additional text";
    const updated = document.createElement("span");
    updated.className = "note-item-date";
    updated.textContent = activeCollection
      ? formatRelativeTime(note.updatedAt)
      : `${note.collection} · ${formatRelativeTime(note.updatedAt)}`;
    button.append(noteTitle, preview, updated);
    button.addEventListener("click", () => selectNote(note.id));
    item.append(rankInput, button, createDailyCheckInput(note, "note-item-daily-check"));
    if (note.favorite) {
      const star = document.createElement("span");
      star.className = "note-item-star";
      star.textContent = "★";
      item.append(star);
    }
    noteList.append(item);
  });
  if (!visible.some((note) => note.id === activeNoteId) && visible[0]) {
    activeNoteId = visible[0].id;
    renderEditor();
  } else if (activeCollection && !visible.length && activeNoteId) {
    activeNoteId = null;
    renderEditor();
  }
}

function updateCollectionSelection() {
  document.querySelectorAll("#collection-list .collection-item").forEach((button) => {
    const selected = (button.dataset.collection || null) === activeCollection;
    button.classList.toggle("active", selected);
    button.setAttribute("aria-pressed", String(selected));
  });
}

function renderEditor() {
  const note = notes.find((item) => item.id === activeNoteId);
  if (!note) {
    titleInput.value = "";
    bodyEditor.innerHTML = "";
    $("#note-date").textContent = "New note";
    $("#note-collection").textContent = "Personal";
    $("#word-count").textContent = "0 words";
    $("#note-cover-image").hidden = true;
    $("#note-cover-image").removeAttribute("src");
    $("#choose-cover").disabled = true;
    $("#remove-cover").hidden = true;
    $("#daily-check-current").checked = false;
    $("#daily-check-current").dataset.noteId = "";
    $("#daily-check-current").disabled = true;
    return;
  }
  titleInput.value = note.title;
  bodyEditor.innerHTML = note.body;
  $("#note-date").textContent = new Intl.DateTimeFormat("en", { month: "long", day: "numeric" }).format(note.updatedAt);
  $("#note-collection").textContent = note.collection;
  $("#editor-location").textContent = `Personal / ${note.collection}`;
  $("#favorite-current").textContent = note.favorite ? "★" : "☆";
  $("#favorite-current").setAttribute("aria-label", note.favorite ? "Remove from favorites" : "Add to favorites");
  $("#favorite-current").title = note.favorite ? "Remove from favorites" : "Add to favorites";
  $("#delete-note").disabled = false;
  const coverImage = $("#note-cover-image");
  const coverUrl = getCoverUrl(note);
  coverImage.hidden = !coverUrl;
  if (coverUrl) coverImage.src = coverUrl;
  else coverImage.removeAttribute("src");
  $("#choose-cover").disabled = false;
  $("#choose-cover").textContent = coverUrl ? "Change cover" : "Add cover";
  $("#remove-cover").hidden = !coverUrl;
  const dailyCheck = $("#daily-check-current");
  dailyCheck.dataset.noteId = note.id;
  dailyCheck.checked = isDailyCheckCurrent(note);
  dailyCheck.setAttribute("aria-label", `Mark ${note.title || "Untitled note"} checked for today`);
  dailyCheck.disabled = false;
  updateWordCount();
}

function selectNote(id) {
  activeNoteId = id;
  renderList();
  renderEditor();
}

function updateWordCount() {
  const text = `${titleInput.value} ${getPlainText(bodyEditor.innerHTML)}`.trim();
  const count = text ? text.split(/\s+/).length : 0;
  $("#word-count").textContent = `${count} ${count === 1 ? "word" : "words"}`;
}

function scheduleSave() {
  const note = notes.find((item) => item.id === activeNoteId);
  if (!note) return;
  note.title = titleInput.value.trimStart();
  note.body = bodyEditor.innerHTML;
  note.updatedAt = Date.now();
  $("#saved-status").innerHTML = '<span class="status-dot" style="background:#e8bc83"></span>Saving';
  updateWordCount();
  renderList();
  clearTimeout(saveTimeout);
  saveTimeout = setTimeout(() => persistNotes(), 350);
}

function createNote() {
  if (!appDataReady) {
    showToast("Wait for the local SQLite database to finish loading.");
    return;
  }
  const collection = activeCollection || "Personal";
  const note = {
    id: `note-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
    title: "",
    collection,
    favorite: false,
    updatedAt: Date.now(),
    rank: getNextCollectionRank(collection),
    body: ""
  };
  notes.unshift(note);
  activeNoteId = note.id;
  $("#note-search").value = "";
  renderList();
  renderEditor();
  titleInput.focus();
  persistNotes({ updateStatus: false });
  showToast("A fresh page, just for you.");
}

function showToast(message) {
  const toast = $("#toast");
  toast.textContent = message;
  toast.classList.add("visible");
  clearTimeout(toastTimeout);
  toastTimeout = setTimeout(() => toast.classList.remove("visible"), 2100);
}

function renderMoneyCategoryOptions() {
  const categories = new Map();
  moneyData.transactions.forEach((transaction) => {
    const category = normalizeMoneyCategory(transaction.category);
    if (category && !categories.has(moneyCategoryKey(category))) {
      categories.set(moneyCategoryKey(category), category);
    }
  });
  const datalist = $("#money-categories");
  datalist.innerHTML = "";
  [...categories.values()].sort((a, b) => a.localeCompare(b)).forEach((category) => {
    const option = document.createElement("option");
    option.value = category;
    datalist.append(option);
  });
}

function renderTransactions() {
  const list = $("#transaction-list");
  const transactions = [...moneyData.transactions].sort((a, b) => (
    b.date.localeCompare(a.date) || (b.createdAt || 0) - (a.createdAt || 0)
  ));
  list.innerHTML = "";
  $("#transaction-empty").hidden = transactions.length > 0;
  transactions.forEach((transaction) => {
    const row = document.createElement("article");
    row.className = "transaction-row";
    const details = document.createElement("div");
    const description = document.createElement("strong");
    description.className = "transaction-description";
    description.textContent = transaction.description;
    const metadata = document.createElement("span");
    metadata.className = "transaction-detail";
    metadata.textContent = `${transaction.category} · ${new Intl.DateTimeFormat(undefined, {
      month: "short",
      day: "numeric",
      year: "numeric"
    }).format(new Date(`${transaction.date}T12:00:00`))}`;
    details.append(description, metadata);

    const side = document.createElement("div");
    side.className = "transaction-side";
    const amount = document.createElement("strong");
    amount.className = `transaction-amount ${transaction.type}`;
    amount.textContent = `${transaction.type === "income" ? "+" : "−"}${formatMoney(transaction.amount)}`;
    const actions = document.createElement("div");
    actions.className = "transaction-actions";
    const edit = document.createElement("button");
    edit.type = "button";
    edit.className = "money-row-action";
    edit.dataset.transactionAction = "edit";
    edit.dataset.transactionId = transaction.id;
    edit.textContent = "Edit";
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "money-row-action danger";
    remove.dataset.transactionAction = "delete";
    remove.dataset.transactionId = transaction.id;
    remove.textContent = "Delete";
    actions.append(edit, remove);
    side.append(amount, actions);
    row.append(details, side);
    list.append(row);
  });
}

function getTransactionPeriod(dateValue, period) {
  const date = new Date(`${dateValue}T12:00:00`);
  if (period === "monthly") {
    const start = new Date(date.getFullYear(), date.getMonth(), 1);
    return {
      key: getLocalDateInputValue(start),
      label: new Intl.DateTimeFormat(undefined, { month: "long", year: "numeric" }).format(start)
    };
  }

  const start = new Date(date.getFullYear(), date.getMonth(), date.getDate());
  start.setDate(start.getDate() - ((start.getDay() + 6) % 7));
  const end = new Date(start.getFullYear(), start.getMonth(), start.getDate() + 6);
  const sameYear = start.getFullYear() === end.getFullYear();
  const startLabel = new Intl.DateTimeFormat(undefined, {
    month: "short",
    day: "numeric",
    year: sameYear ? undefined : "numeric"
  }).format(start);
  const endLabel = new Intl.DateTimeFormat(undefined, {
    month: "short",
    day: "numeric",
    year: "numeric"
  }).format(end);
  return {
    key: getLocalDateInputValue(start),
    label: `${startLabel} – ${endLabel}`
  };
}

function renderNetIncomeByPeriod() {
  const list = $("#net-period-list");
  const period = moneyData.netPeriod;
  list.innerHTML = "";
  $("#net-period-empty").hidden = moneyData.transactions.length > 0;
  document.querySelectorAll(".period-tab").forEach((button) => {
    const active = button.dataset.period === period;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  });

  const groups = new Map();
  moneyData.transactions.forEach((transaction) => {
    const periodInfo = getTransactionPeriod(transaction.date, period);
    if (!groups.has(periodInfo.key)) {
      groups.set(periodInfo.key, { ...periodInfo, income: 0, expenses: 0, count: 0 });
    }
    const group = groups.get(periodInfo.key);
    if (transaction.type === "income") group.income += transaction.amount;
    else group.expenses += transaction.amount;
    group.count += 1;
  });

  [...groups.values()]
    .sort((a, b) => b.key.localeCompare(a.key))
    .forEach((group) => {
      const net = roundMoneyAmount(group.income - group.expenses);
      const row = document.createElement("article");
      row.className = "net-period-row";
      const details = document.createElement("div");
      const label = document.createElement("strong");
      label.textContent = group.label;
      const breakdown = document.createElement("span");
      breakdown.className = "net-period-breakdown";
      breakdown.textContent = `Income ${formatMoney(roundMoneyAmount(group.income))} · Expenses ${formatMoney(roundMoneyAmount(group.expenses))} · ${group.count} ${group.count === 1 ? "entry" : "entries"}`;
      details.append(label, breakdown);
      const total = document.createElement("strong");
      total.className = `net-period-total${net > 0 ? " positive" : net < 0 ? " negative" : ""}`;
      total.textContent = formatMoney(net);
      row.append(details, total);
      list.append(row);
    });
}

function appendChartElement(svg, name, attributes, text = "") {
  const element = document.createElementNS("http://www.w3.org/2000/svg", name);
  Object.entries(attributes).forEach(([key, value]) => element.setAttribute(key, String(value)));
  element.classList.add("fd-chart-generated");
  if (text) element.textContent = text;
  svg.append(element);
  return element;
}

function renderFixedDepositEstimate() {
  const settings = moneyData.fixedDeposit;
  const dailyRate = settings.annualRate / 100 / 365;
  const termDays = Math.round(settings.termMonths * 365 / 12);
  const firstPayout = settings.principal * dailyRate;
  const maturityValue = settings.principal * Math.pow(1 + dailyRate, termDays);
  const interest = maturityValue - settings.principal;
  $("#fd-principal").value = String(settings.principal);
  $("#fd-annual-rate").value = String(settings.annualRate);
  $("#fd-term-months").value = String(settings.termMonths);
  $("#fd-daily-rate").textContent = `${(dailyRate * 100).toFixed(4)}%`;
  $("#fd-daily-payout").textContent = formatMoney(roundMoneyAmount(firstPayout));
  $("#fd-maturity-value").textContent = formatMoney(roundMoneyAmount(maturityValue));

  const chart = $("#fixed-deposit-chart");
  chart.querySelectorAll(".fd-chart-generated").forEach((element) => element.remove());
  const left = 58;
  const right = 620;
  const top = 18;
  const bottom = 205;
  const chartHeight = bottom - top;
  const maxValue = Math.max(maturityValue, settings.principal, 1);
  const yFor = (value) => bottom - (value / maxValue) * chartHeight;
  const principalY = yFor(settings.principal);

  [0, 0.5, 1].forEach((ratio) => {
    const y = top + chartHeight * ratio;
    const value = maxValue * (1 - ratio);
    appendChartElement(chart, "line", {
      x1: left, y1: y, x2: right, y2: y, class: "fd-chart-gridline"
    });
    appendChartElement(chart, "text", {
      x: left - 8, y: y + 4, "text-anchor": "end", class: "fd-chart-label"
    }, formatMoney(value));
  });
  appendChartElement(chart, "line", {
    x1: left, y1: principalY, x2: right, y2: principalY, class: "fd-chart-principal"
  });

  const sampleCount = Math.min(Math.max(settings.termMonths, 12), 48);
  const points = [];
  for (let index = 0; index <= sampleCount; index += 1) {
    const progress = index / sampleCount;
    const value = settings.principal * Math.pow(1 + dailyRate, termDays * progress);
    const x = left + (right - left) * progress;
    points.push({ x, y: yFor(value) });
  }
  const linePath = points.map((point, index) => `${index ? "L" : "M"} ${point.x} ${point.y}`).join(" ");
  const areaPath = `${linePath} L ${right} ${bottom} L ${left} ${bottom} Z`;
  appendChartElement(chart, "path", { d: areaPath, class: "fd-chart-area" });
  appendChartElement(chart, "path", { d: linePath, class: "fd-chart-projection" });
  appendChartElement(chart, "text", {
    x: left, y: 233, "text-anchor": "start", class: "fd-chart-label"
  }, "Today");
  appendChartElement(chart, "text", {
    x: right, y: 233, "text-anchor": "end", class: "fd-chart-label"
  }, `${settings.termMonths} months`);
  $("#fd-chart-description").textContent = `Estimated principal and reinvested daily interest over ${termDays} days. Estimated interest is ${formatMoney(roundMoneyAmount(interest))}.`;
}

function renderMoneyPage() {
  if (!$("#transaction-date").value) $("#transaction-date").value = getLocalDateInputValue();
  const now = new Date();
  const monthKey = getCurrentMonthKey(now);
  $("#money-month-label").textContent = `Current month · ${new Intl.DateTimeFormat(undefined, {
    month: "long",
    year: "numeric"
  }).format(now)}`;
  const monthTransactions = moneyData.transactions.filter((transaction) => transaction.date.startsWith(monthKey));
  const income = roundMoneyAmount(monthTransactions
    .filter((transaction) => transaction.type === "income")
    .reduce((total, transaction) => total + transaction.amount, 0));
  const expenses = roundMoneyAmount(monthTransactions
    .filter((transaction) => transaction.type === "expense")
    .reduce((total, transaction) => total + transaction.amount, 0));
  $("#money-income-total").textContent = formatMoney(income);
  $("#money-net-total").textContent = formatMoney(roundMoneyAmount(income - expenses));
  renderMoneyCategoryOptions();
  renderTransactions();
  renderNetIncomeByPeriod();
  renderFixedDepositEstimate();
}

function setActivePage(page) {
  const showMoney = page === "money";
  $("#notes-sidebar").hidden = showMoney;
  $("#notes-view").hidden = showMoney;
  $("#money-view").hidden = !showMoney;
  $("#notes-topbar-actions").hidden = showMoney;
  $("#active-page-label").textContent = showMoney ? "Money" : "Notes";
  $("#notes-tab").classList.toggle("active", !showMoney);
  $("#money-tab").classList.toggle("active", showMoney);
  if (showMoney) {
    $("#notes-tab").removeAttribute("aria-current");
    $("#money-tab").setAttribute("aria-current", "page");
    document.title = "Money · Personal notes";
    renderMoneyPage();
  } else {
    $("#money-tab").removeAttribute("aria-current");
    $("#notes-tab").setAttribute("aria-current", "page");
    document.title = "Personal notes";
  }
}

function resetTransactionForm() {
  $("#transaction-form").reset();
  $("#transaction-date").value = getLocalDateInputValue();
  $("#transaction-type").value = "expense";
  $("#transaction-submit").textContent = "Add transaction";
  $("#transaction-cancel").hidden = true;
  editingTransactionId = null;
}

function editTransaction(transaction) {
  editingTransactionId = transaction.id;
  $("#transaction-date").value = transaction.date;
  $("#transaction-type").value = transaction.type;
  $("#transaction-description").value = transaction.description;
  $("#transaction-category").value = transaction.category;
  $("#transaction-amount").value = transaction.amount.toFixed(2);
  $("#transaction-submit").textContent = "Save changes";
  $("#transaction-cancel").hidden = false;
  $("#transaction-description").focus();
}

function showDataResult(element, message, isError = false) {
  element.textContent = message;
  element.classList.toggle("error", isError);
  element.hidden = false;
}

async function localDataRequest(path, options = {}) {
  let response;
  try {
    response = await fetch(path, {
      cache: "no-store",
      ...options
    });
  } catch (error) {
    throw new Error("Could not reach Stillnote’s local server. Confirm it is running, then try again.");
  }
  const contentType = response.headers.get("content-type") || "";
  if (!contentType.includes("application/json")) {
    throw new Error(`The local server returned an unexpected response (${response.status}).`);
  }
  let payload;
  try {
    payload = await response.json();
  } catch (error) {
    throw new Error("The local server returned invalid JSON. No data was changed.");
  }
  if (!response.ok) throw new Error(payload.error || `Local data request failed (${response.status}).`);
  return { payload, response };
}

function imageBlobFromBase64(encoded, mimeType) {
  const binary = atob(encoded);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) {
    bytes[index] = binary.charCodeAt(index);
  }
  return new Blob([bytes], { type: mimeType });
}

async function loadSqliteData() {
  appDataReady = false;
  const { payload } = await localDataRequest("/api/app-data");
  if (!payload.data || !Array.isArray(payload.data.notes)
      || !Array.isArray(payload.data.covers)) {
    throw new Error("The local server returned an invalid SQLite data response.");
  }

  const oldActiveNoteId = activeNoteId;
  for (const noteId of coverObjectUrls.keys()) revokeCoverObjectUrl(noteId);
  notes = payload.data.notes;
  moneyData = normalizeMoneyData(payload.data.money);
  const ranksChanged = initializeCollectionRanks();

  const notesById = new Set(notes.map((note) => note.id));
  payload.data.covers.forEach((cover) => {
    if (!cover.orphaned && notesById.has(cover.noteId)) {
      setCoverObjectUrl(cover.noteId, imageBlobFromBase64(cover.dataBase64, cover.mimeType));
    }
  });

  activeNoteId = notesById.has(oldActiveNoteId) ? oldActiveNoteId : notes[0]?.id ?? null;
  appDataReady = true;
  updateCollectionSelection();
  renderList();
  renderEditor();
  renderMoneyPage();
  refreshDailyChecks();
  $("#saved-status").innerHTML = '<span class="status-dot"></span>Saved to SQLite';
  $("#money-save-status").textContent = "Saved to SQLite";

  if (ranksChanged) await persistNotes({ updateStatus: false });
  return payload;
}

async function hasLegacyBrowserData() {
  try {
    const savedNotes = localStorage.getItem(STORAGE_KEY);
    if (savedNotes !== null) {
      const parsedNotes = JSON.parse(savedNotes);
      if (!Array.isArray(parsedNotes) || parsedNotes.length > 0) return true;
    }

    const savedMoney = localStorage.getItem(MONEY_STORAGE_KEY);
    if (savedMoney !== null) {
      const parsedMoney = JSON.parse(savedMoney);
      if (!parsedMoney || typeof parsedMoney !== "object" || Array.isArray(parsedMoney)) return true;
      const deposit = parsedMoney.fixedDeposit || {};
      if (parsedMoney.transactions !== undefined && !Array.isArray(parsedMoney.transactions)) return true;
      if ((Array.isArray(parsedMoney.transactions) && parsedMoney.transactions.length > 0)
          || (deposit.principal ?? 0) !== 0 || (deposit.annualRate ?? 0) !== 0
          || (deposit.termMonths ?? 12) !== 12
          || parsedMoney.netPeriod === "monthly"
          || (parsedMoney.extra && Object.keys(parsedMoney.extra).length > 0)) {
        return true;
      }
      const knownKeys = new Set(["transactions", "fixedDeposit", "netPeriod", "extra"]);
      if (Object.keys(parsedMoney).some((key) => !knownKeys.has(key))) return true;
    }
  } catch (error) {
    console.warn("Could not inspect legacy browser records; they have not been changed.", error);
    return true;
  }

  if (window.indexedDB && typeof window.indexedDB.databases === "function") {
    try {
      const databases = await window.indexedDB.databases();
      if (databases.some((database) => database.name === COVER_DATABASE_NAME)) {
        return (await getCoverRecords()).length > 0;
      }
    } catch (error) {
      console.warn("Could not inspect legacy browser covers; they have not been changed.", error);
      return true;
    }
  }
  return false;
}

async function initializeSqliteApp() {
  $("#saved-status").textContent = "Loading local SQLite…";
  $("#money-save-status").textContent = "Loading local SQLite…";
  try {
    const payload = await loadSqliteData();
    if (!payload.database?.hasData && await hasLegacyBrowserData()) {
      showDataResult(
        $("#browser-import-result"),
        "Older browser data was found at this address. Scan and import it before adding new SQLite data; importing never deletes the browser copy."
      );
      openDataTools();
    }
  } catch (error) {
    appDataReady = false;
    $("#saved-status").textContent = "Could not load SQLite";
    $("#money-save-status").textContent = "Could not load SQLite";
    console.error("Could not load app data from SQLite.", error);
    showToast(error.message || "Could not load the local SQLite database. Restart Stillnote and try again.");
  }
}

async function blobToBase64(blob) {
  if (!(blob instanceof Blob) || blob.size < 1 || blob.size > MAX_COVER_SIZE_BYTES) {
    throw new Error("A browser cover is missing, invalid, or larger than the 20 MiB import limit.");
  }
  const bytes = new Uint8Array(await blob.arrayBuffer());
  let binary = "";
  const chunkSize = 0x8000;
  for (let offset = 0; offset < bytes.length; offset += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + chunkSize));
  }
  return btoa(binary);
}

function coverFromDataUrl(note) {
  if (typeof note.cover !== "string" || !note.cover.startsWith("data:image/")) return null;
  const match = note.cover.match(/^data:(image\/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=]+)$/);
  if (!match) throw new Error(`The saved cover for “${note.title || note.id}” is not a supported image.`);
  return { noteId: note.id, mimeType: match[1], dataBase64: match[2] };
}

async function collectBrowserMigrationPayload() {
  let notes;
  let money;
  try {
    const savedNotes = localStorage.getItem(STORAGE_KEY);
    notes = savedNotes === null ? [] : JSON.parse(savedNotes);
    const savedMoney = localStorage.getItem(MONEY_STORAGE_KEY);
    money = savedMoney === null
      ? { transactions: [], fixedDeposit: { principal: 0, annualRate: 0, termMonths: 12 }, netPeriod: "weekly" }
      : JSON.parse(savedMoney);
  } catch (error) {
    throw new Error("Saved browser data could not be read as JSON. It was left unchanged.");
  }
  if (!Array.isArray(notes)) throw new Error("Saved notes are not a list. No data was imported.");
  if (!money || typeof money !== "object" || Array.isArray(money)) {
    throw new Error("Saved Money data is not an object. No data was imported.");
  }

  const coversById = new Map();
  notes.forEach((note) => {
    if (!note || typeof note !== "object" || typeof note.id !== "string") {
      throw new Error("A saved note has no valid ID. No data was imported.");
    }
    const cover = coverFromDataUrl(note);
    if (cover) {
      coversById.set(cover.noteId, cover);
    } else if (note.cover !== undefined && note.cover !== null && note.cover !== "") {
      throw new Error(`The saved cover for “${note.title || note.id}” is not a supported image.`);
    }
  });

  let storedCovers;
  try {
    storedCovers = await getCoverRecords();
  } catch (error) {
    throw new Error("Browser image storage could not be read. It was left unchanged.");
  }
  for (const record of storedCovers) {
    if (!record || typeof record.noteId !== "string") {
      throw new Error("A browser cover record has an invalid ID. No data was imported.");
    }
    const blob = record.blob;
    coversById.set(record.noteId, {
      noteId: record.noteId,
      mimeType: blob?.type || "",
      dataBase64: await blobToBase64(blob)
    });
  }

  return {
    sourceOrigin: location.origin,
    notes,
    covers: [...coversById.values()],
    money
  };
}

function formatDataCounts(counts) {
  const count = (value, singular, plural = `${singular}s`) => `${value} ${value === 1 ? singular : plural}`;
  return `${count(counts.notes, "note")}, ${count(counts.covers, "cover image")}, and ${count(counts.transactions, "money transaction")}`;
}

function openDataTools() {
  $("#data-source-origin").textContent = location.origin;
  $("#data-tools-dialog").showModal();
}

$("#data-tools-open").addEventListener("click", openDataTools);
$("#data-tools-close").addEventListener("click", () => $("#data-tools-dialog").close());
$("#data-tools-dialog").addEventListener("click", (event) => {
  if (event.target === $("#data-tools-dialog")) $("#data-tools-dialog").close();
});

$("#browser-import-preview").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  const result = $("#browser-import-result");
  const confirm = $("#browser-import-confirm");
  confirm.hidden = true;
  pendingBrowserImport = null;
  button.disabled = true;
  showDataResult(result, "Reading saved data from this browser origin…");
  try {
    const payload = await collectBrowserMigrationPayload();
    const { payload: preview } = await localDataRequest("/api/migration/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    pendingBrowserImport = payload;
    const counts = preview.counts;
    const existing = preview.existing;
    $("#browser-import-counts").textContent =
      `Found ${formatDataCounts(counts)} at ${location.origin}. ` +
      `SQLite currently has ${formatDataCounts({
        notes: existing.noteCount,
        covers: existing.coverCount,
        transactions: existing.transactionCount
      })}.`;
    if (preview.alreadyImported) {
      pendingBrowserImport = null;
      showDataResult(result, "These exact browser records have already been imported. The browser data remains untouched.");
    } else if (!preview.canImport) {
      pendingBrowserImport = null;
      showDataResult(result, "SQLite already contains data. Import is blocked to prevent overwriting it; export a backup or use the restore workflow.", true);
    } else if (counts.notes + counts.covers + counts.transactions === 0) {
      pendingBrowserImport = null;
      showDataResult(result, "No saved notes, covers, or transactions were found at this browser origin.");
    } else {
      result.hidden = true;
      confirm.hidden = false;
    }
  } catch (error) {
    showDataResult(result, error.message || "Browser data could not be previewed.", true);
  } finally {
    button.disabled = false;
  }
});

$("#browser-import-apply").addEventListener("click", async (event) => {
  if (!pendingBrowserImport) return;
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const { payload } = await localDataRequest("/api/migration/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(pendingBrowserImport)
    });
    pendingBrowserImport = null;
    $("#browser-import-confirm").hidden = true;
    try {
      await loadSqliteData();
    } catch (error) {
      showDataResult(
        $("#browser-import-result"),
        `Import completed, but the app could not reload SQLite data: ${error.message}`,
        true
      );
      return;
    }
    showDataResult(
      $("#browser-import-result"),
      `Imported ${formatDataCounts(payload.counts)} into SQLite. Your localStorage and IndexedDB records were not deleted.`
    );
  } catch (error) {
    showDataResult($("#browser-import-result"), error.message || "Browser import failed; the browser records were left unchanged.", true);
  } finally {
    button.disabled = false;
  }
});

$("#backup-download").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  const result = $("#backup-result");
  $("#restore-confirm").hidden = true;
  pendingBackupRestore = null;
  button.disabled = true;
  showDataResult(result, "Creating a versioned backup from SQLite…");
  try {
    let response;
    try {
      response = await fetch("/api/backup", { cache: "no-store" });
    } catch (error) {
      throw new Error("Could not reach Stillnote’s local server. Confirm it is running, then try again.");
    }
    if (!response.ok) {
      let payload = {};
      try {
        payload = await response.json();
      } catch (error) {
        payload = {};
      }
      throw new Error(payload.error || `Local backup failed (${response.status}).`);
    }
    const blob = await response.blob();
    const disposition = response.headers.get("content-disposition") || "";
    const match = disposition.match(/filename="([^"]+)"/);
    const filename = match ? match[1] : "stillnote-backup.json";
    const objectUrl = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = objectUrl;
    link.download = filename;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
    showDataResult(result, `Backup downloaded as ${filename}. Keep a copy somewhere safe.`);
  } catch (error) {
    showDataResult(result, error.message || "Backup could not be downloaded.", true);
  } finally {
    button.disabled = false;
  }
});

$("#backup-file").addEventListener("change", async (event) => {
  const file = event.currentTarget.files[0];
  const result = $("#backup-result");
  const confirm = $("#restore-confirm");
  confirm.hidden = true;
  pendingBackupRestore = null;
  if (!file) return;
  if (file.size > 512 * 1024 * 1024) {
    showDataResult(result, "This backup is larger than the 512 MiB restore limit.", true);
    event.currentTarget.value = "";
    return;
  }
  showDataResult(result, `Validating ${file.name}…`);
  try {
    const backup = JSON.parse(await file.text());
    const { payload: preview } = await localDataRequest("/api/backup/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(backup)
    });
    pendingBackupRestore = backup;
    const existing = preview.existing;
    $("#restore-counts").textContent =
      `Backup contains ${formatDataCounts(preview.incoming)}. Current SQLite data has ` +
      `${formatDataCounts({
        notes: existing.noteCount,
        covers: existing.coverCount,
        transactions: existing.transactionCount
      })}. Confirming restore replaces SQLite data; an automatic pre-restore database copy will be saved first. Browser storage is not changed.`;
    result.hidden = true;
    confirm.hidden = false;
  } catch (error) {
    showDataResult(result, error.message || "Backup could not be validated. Current SQLite data is unchanged.", true);
  }
});

$("#backup-restore-apply").addEventListener("click", async (event) => {
  if (!pendingBackupRestore) return;
  if (!window.confirm("Replace all SQLite app data with this backup? A pre-restore database copy will be saved first. Browser localStorage and IndexedDB will not be changed.")) {
    return;
  }
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const { payload } = await localDataRequest("/api/backup/restore", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(pendingBackupRestore)
    });
    pendingBackupRestore = null;
    $("#restore-confirm").hidden = true;
    $("#backup-file").value = "";
    try {
      await loadSqliteData();
    } catch (error) {
      showDataResult(
        $("#backup-result"),
        `Restore completed, but the app could not reload SQLite data: ${error.message}. Your pre-restore copy is available.`,
        true
      );
      return;
    }
    showDataResult(
      $("#backup-result"),
      `Restored ${formatDataCounts(payload.restored)}. A pre-restore SQLite copy was saved at ${payload.safetyBackup}. Browser storage was left unchanged.`
    );
  } catch (error) {
    showDataResult($("#backup-result"), error.message || "Restore failed. Existing SQLite data was not changed.", true);
  } finally {
    button.disabled = false;
  }
});

$("#notes-tab").addEventListener("click", () => setActivePage("notes"));
$("#money-tab").addEventListener("click", () => setActivePage("money"));

$("#net-period-tabs").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-period]");
  if (!button || button.dataset.period === moneyData.netPeriod) return;
  const previousPeriod = moneyData.netPeriod;
  moneyData.netPeriod = button.dataset.period;
  if (!await persistMoneyData()) {
    moneyData.netPeriod = previousPeriod;
    return;
  }
  renderNetIncomeByPeriod();
});

$("#fixed-deposit-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const principal = $("#fd-principal").valueAsNumber;
  const annualRate = $("#fd-annual-rate").valueAsNumber;
  const termMonths = $("#fd-term-months").valueAsNumber;
  const termDays = Math.round(termMonths * 365 / 12);
  const dailyRate = annualRate / 100 / 365;
  const projectedValue = principal * Math.pow(1 + dailyRate, termDays);
  if (!Number.isFinite(principal) || principal < 0
      || !Number.isFinite(annualRate) || annualRate < 0 || annualRate > 100
      || !Number.isInteger(termMonths) || termMonths < 1 || termMonths > 360
      || !Number.isFinite(projectedValue)) {
    showToast("Enter a valid principal, annual rate (0–100%), and term (1–360 months).");
    return;
  }
  const previousDeposit = { ...moneyData.fixedDeposit };
  moneyData.fixedDeposit = { principal, annualRate, termMonths };
  if (!await persistMoneyData()) {
    moneyData.fixedDeposit = previousDeposit;
    renderFixedDepositEstimate();
    return;
  }
  renderFixedDepositEstimate();
  showToast("Fixed deposit estimate updated");
});

$("#transaction-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const amount = roundMoneyAmount($("#transaction-amount").valueAsNumber);
  const description = $("#transaction-description").value.trim();
  const category = normalizeMoneyCategory($("#transaction-category").value);
  const date = $("#transaction-date").value;
  if (!Number.isFinite(amount) || amount <= 0 || !description || !category || !date) {
    showToast("Add a description, category, date, and amount above zero.");
    return;
  }

  const transactionValues = {
    type: $("#transaction-type").value,
    description,
    category,
    amount,
    date
  };
  const editingIndex = moneyData.transactions.findIndex((item) => item.id === editingTransactionId);
  const previousTransaction = editingIndex >= 0 ? { ...moneyData.transactions[editingIndex] } : null;
  let transaction;
  if (editingTransactionId) {
    if (!previousTransaction) {
      showToast("That transaction is no longer available.");
      resetTransactionForm();
      return;
    }
    transaction = moneyData.transactions[editingIndex];
    Object.assign(transaction, transactionValues);
  } else {
    transaction = {
      id: `money-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
      ...transactionValues,
      createdAt: Date.now()
    };
    moneyData.transactions.push(transaction);
  }
  if (!await persistMoneyData()) {
    if (previousTransaction) moneyData.transactions[editingIndex] = previousTransaction;
    else moneyData.transactions = moneyData.transactions.filter((item) => item.id !== transaction.id);
    return;
  }
  resetTransactionForm();
  renderMoneyPage();
  showToast(previousTransaction ? "Transaction updated" : "Transaction added");
});

$("#transaction-cancel").addEventListener("click", resetTransactionForm);
$("#transaction-list").addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-transaction-action]");
  if (!button) return;
  const transaction = moneyData.transactions.find((item) => item.id === button.dataset.transactionId);
  if (!transaction) return;
  if (button.dataset.transactionAction === "edit") {
    editTransaction(transaction);
    return;
  }
  if (!window.confirm(`Delete "${transaction.description}"?`)) return;
  const previousTransactions = moneyData.transactions;
  moneyData.transactions = previousTransactions.filter((item) => item.id !== transaction.id);
  if (!await persistMoneyData()) {
    moneyData.transactions = previousTransactions;
    return;
  }
  if (editingTransactionId === transaction.id) resetTransactionForm();
  renderMoneyPage();
  showToast("Transaction deleted");
});

$("#new-note").addEventListener("click", createNote);
$("#create-inline").addEventListener("click", createNote);
$("#note-search").addEventListener("input", renderList);
$("#collection-list").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-collection]");
  if (!button) return;
  activeCollection = button.dataset.collection || null;
  updateCollectionSelection();
  renderList();
});
$("#choose-cover").addEventListener("click", () => {
  if (activeNoteId) $("#cover-upload").click();
});
$("#cover-upload").addEventListener("change", async (event) => {
  const file = event.currentTarget.files[0];
  const targetNoteId = activeNoteId;
  event.currentTarget.value = "";
  if (!file || !targetNoteId) return;
  if (!file.type.startsWith("image/")) {
    showToast("Choose a supported image file.");
    return;
  }
  if (file.size > MAX_COVER_SIZE_BYTES) {
    showToast("Choose an image smaller than 20 MB.");
    return;
  }

  const temporaryUrl = URL.createObjectURL(file);
  try {
    const image = new Image();
    image.src = temporaryUrl;
    await image.decode();
  } catch (error) {
    console.error("Could not decode the selected note cover.", error);
    showToast("This browser couldn't display that image format.");
    return;
  } finally {
    URL.revokeObjectURL(temporaryUrl);
  }

  const note = notes.find((item) => item.id === targetNoteId);
  if (!note) return;
  const hadPreviousCover = Boolean(getCoverUrl(note));
  try {
    await saveCoverRecord(targetNoteId, file);
  } catch (error) {
    showCoverStorageError(error, "save");
    return;
  }

  if (!notes.some((item) => item.id === targetNoteId)) {
    try {
      await deleteCoverRecord(targetNoteId);
    } catch (error) {
      showCoverStorageError(error, "clean up");
    }
    return;
  }

  const previousUpdatedAt = note.updatedAt;
  const previousLegacyCover = note.cover;
  setCoverObjectUrl(targetNoteId, file);
  delete note.cover;
  note.updatedAt = Date.now();
  const metadataSaved = await persistNotes();
  if (!metadataSaved) {
    note.updatedAt = previousUpdatedAt;
    if (previousLegacyCover) note.cover = previousLegacyCover;
  }
  renderList();
  if (activeNoteId === targetNoteId) renderEditor();
  showToast(metadataSaved
    ? hadPreviousCover ? "Cover replaced" : "Cover added"
    : "Cover saved, but note details couldn't be updated.");
});
$("#remove-cover").addEventListener("click", async () => {
  const note = notes.find((item) => item.id === activeNoteId);
  if (!note || !getCoverUrl(note)) return;
  const hadLegacyCover = Boolean(note.cover);
  const previousLegacyCover = note.cover;
  const previousUpdatedAt = note.updatedAt;
  try {
    await deleteCoverRecord(note.id);
  } catch (error) {
    showCoverStorageError(error, "remove");
    return;
  }

  revokeCoverObjectUrl(note.id);
  delete note.cover;
  note.updatedAt = Date.now();
  const metadataSaved = await persistNotes();
  if (!metadataSaved) {
    note.updatedAt = previousUpdatedAt;
    if (hadLegacyCover) note.cover = previousLegacyCover;
  }
  renderList();
  renderEditor();
  showToast(metadataSaved
    ? "Cover removed"
    : hadLegacyCover ? "Couldn't save the cover removal; it may return after reload." : "Cover removed, but the edit time couldn't be saved.");
});
titleInput.addEventListener("input", scheduleSave);
bodyEditor.addEventListener("input", scheduleSave);

$("#favorite-current").addEventListener("click", async () => {
  const note = notes.find((item) => item.id === activeNoteId);
  if (!note) return;
  const previousFavorite = note.favorite;
  note.favorite = !note.favorite;
  if (!await persistNotes()) {
    note.favorite = previousFavorite;
    renderList();
    renderEditor();
    return;
  }
  renderList();
  renderEditor();
  showToast(note.favorite ? "Added to favorites" : "Removed from favorites");
});

$("#delete-note").addEventListener("click", async () => {
  const note = notes.find((item) => item.id === activeNoteId);
  if (!note || !window.confirm(`Delete "${note.title || "Untitled note"}"?`)) return;
  const previousNotes = notes;
  const previousActiveNoteId = activeNoteId;
  notes = notes.filter((item) => item.id !== note.id);
  activeNoteId = notes[0]?.id ?? null;
  if (!await persistNotes()) {
    notes = previousNotes;
    activeNoteId = previousActiveNoteId;
    renderList();
    renderEditor();
    return;
  }
  revokeCoverObjectUrl(note.id);
  renderList();
  renderEditor();
  showToast("Note deleted");
});

$("#copy-link").addEventListener("click", async () => {
  const note = notes.find((item) => item.id === activeNoteId);
  if (!note) return;
  const text = `${note.title}\n\n${getPlainText(note.body)}`.trim();
  try {
    await navigator.clipboard.writeText(text);
    showToast("Note copied to clipboard");
  } catch (error) {
    console.warn("Clipboard access is unavailable.", error);
    showToast("Clipboard access isn't available here");
  }
});

document.addEventListener("keydown", (event) => {
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
    event.preventDefault();
    $("#note-search").focus();
  }
  if (event.key === "/" && !["INPUT", "TEXTAREA"].includes(document.activeElement.tagName) && document.activeElement !== bodyEditor) {
    event.preventDefault();
    $("#note-search").focus();
  }
  if (event.key.toLowerCase() === "n" && !["INPUT", "TEXTAREA"].includes(document.activeElement.tagName) && document.activeElement !== bodyEditor) {
    event.preventDefault();
    createNote();
  }
});

$("#daily-check-current").addEventListener("change", (event) => {
  const noteId = event.currentTarget.dataset.noteId;
  if (noteId) setDailyCheck(noteId, event.currentTarget.checked);
});

window.addEventListener("focus", () => {
  refreshDailyChecks();
  if (!$("#money-view").hidden) renderMoneyPage();
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) {
    refreshDailyChecks();
    if (!$("#money-view").hidden) renderMoneyPage();
  }
});

updateCollectionSelection();
renderList();
renderEditor();
initializeSqliteApp();
