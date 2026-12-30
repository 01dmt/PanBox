export function isCurrentResource(item, id) {
  return id != null && item?.id === id;
}

// Used as a functional state update so a late response sees the current selection.
export function applyResourceResponse(current, response) {
  return isCurrentResource(current, response?.id) ? response : current;
}
