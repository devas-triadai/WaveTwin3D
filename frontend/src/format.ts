export const DEG = 180 / Math.PI;

export const signed = (value: number, digits: number) => {
  const text = value.toFixed(digits);
  // Avoid "-0.0".
  return Number(text) === 0 ? (0).toFixed(digits) : value > 0 ? `+${text}` : text;
};

export const degrees = (rad: number, digits = 2) => `${signed(rad * DEG, digits)}°`;
