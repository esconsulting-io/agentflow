import type {Route} from '@playwright/test';
import {sdk3LabWire} from '../fixtures/sdk3-contract';
export function labFulfill(route:Route,options:NonNullable<Parameters<Route['fulfill']>[0]>){return route.fulfill({...options,...(options.json===undefined?{}:{json:sdk3LabWire(options.json)})});}
