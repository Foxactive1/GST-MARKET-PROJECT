/**
 * gstIDB — armazenamento chave/valor em IndexedDB (script clássico, sem módulos)
 * Gst Tech / Supermercado Pro
 *
 * Carregar ANTES de state.js.
 * As promessas só resolvem quando a transação foi gravada no disco (oncomplete).
 */
window.gstIDB = (function () {
  'use strict';

  var DB_NAME = 'GstMarketDB';
  var STORE = 'kv';
  var VERSION = 1;
  var dbPromise = null;

  function open() {
    if (!('indexedDB' in window)) {
      return Promise.reject(new Error('IndexedDB indisponível'));
    }
    if (!dbPromise) {
      dbPromise = new Promise(function (resolve, reject) {
        var req = indexedDB.open(DB_NAME, VERSION);
        req.onupgradeneeded = function () {
          if (!req.result.objectStoreNames.contains(STORE)) {
            req.result.createObjectStore(STORE);
          }
        };
        req.onsuccess = function () {
          var db = req.result;
          db.onversionchange = function () { db.close(); dbPromise = null; };
          resolve(db);
        };
        req.onerror = function () { dbPromise = null; reject(req.error); };
        req.onblocked = function () { dbPromise = null; reject(new Error('IndexedDB bloqueado por outra aba')); };
      });
    }
    return dbPromise;
  }

  function run(mode, fn) {
    return open().then(function (db) {
      return new Promise(function (resolve, reject) {
        var tx = db.transaction(STORE, mode);
        var result;
        var req = fn(tx.objectStore(STORE));
        if (req) req.onsuccess = function () { result = req.result; };
        tx.oncomplete = function () { resolve(result); };
        tx.onerror = tx.onabort = function () { reject(tx.error); };
      });
    });
  }

  return {
    open: open,
    get: function (key) { return run('readonly', function (s) { return s.get(key); }); },
    set: function (key, value) { return run('readwrite', function (s) { return s.put(value, key); }); },
    delete: function (key) { return run('readwrite', function (s) { return s.delete(key); }); },
    // Pede ao navegador para não apagar os dados offline sob pressão de espaço.
    persist: function () {
      return (navigator.storage && navigator.storage.persist) ? navigator.storage.persist() : Promise.resolve(false);
    }
  };
})();
