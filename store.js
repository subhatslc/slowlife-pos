const connection = new Promise((resolve, reject) => {
  const request = indexedDB.open('slowlife-stall-pos', 1);
  request.onupgradeneeded = () => request.result.createObjectStore('register');
  request.onsuccess = () => resolve(request.result);
  request.onerror = () => reject(request.error);
});

// The read and write share one transaction so concurrent tabs cannot deduct stale stock.
export async function transaction(change) {
  const database = await connection;
  return new Promise((resolve, reject) => {
    const tx = database.transaction('register', change ? 'readwrite' : 'readonly');
    const store = tx.objectStore('register');
    const request = store.get('state');
    let state;
    let error;
    request.onsuccess = () => {
      state = request.result ?? { products: [], sales: [], movements: [] };
      if (!change) return;
      try {
        change(state);
        store.put(state, 'state');
      } catch (cause) {
        error = cause;
        tx.abort();
      }
    };
    tx.oncomplete = () => resolve(state);
    tx.onabort = () => reject(error ?? tx.error ?? new Error('The change could not be saved.'));
  });
}
