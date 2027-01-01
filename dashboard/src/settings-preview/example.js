// Vite-only example. Never used when live reads fail.
import {common,defaults} from "../settingsData.js";
export const example={
  revision:0,waveMode:"ASSIST",equity:"5000",maxLeverage:"40",risk:defaults,
  general:{...common,rounds:Number(common.rounds),hours:Number(common.hours),min:Number(common.min)}
};
