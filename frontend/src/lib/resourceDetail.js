export function isCurrentResource(item, id) {
  return id != null && item?.id === id;
}
