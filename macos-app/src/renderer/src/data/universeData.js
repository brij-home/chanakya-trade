/**
 * ChanakyaTrade — Comprehensive Institutional Indian Market Universe & Search Engine
 * Covers 500+ Equities (NIFTY 50, Next 50, F&O Universe, Midcaps, Smallcaps),
 * Benchmark & Sectoral Indices, Leading ETFs, MCX Commodities, and Currency Derivatives.
 */

import { resolveSidecarBaseUrl } from '../hooks/useAPI'

export const INDIAN_UNIVERSE = [
  // ─────────────────────────────────────────────────────────────
  // 1. BENCHMARK & SECTORAL INDICES
  // ─────────────────────────────────────────────────────────────
  { symbol: 'NIFTY50', name: 'NIFTY 50 Benchmark Index', sector: 'Index', subIndustry: 'Benchmark', type: 'index', capTier: 'LARGE', lotSize: 65, isFO: true, aliases: ['nifty', 'nifty 50', 'nifty fifty', 'index', 'benchmark', 'nse'] },
  { symbol: 'BANKNIFTY', name: 'NIFTY Bank Banking Index', sector: 'Banking', subIndustry: 'Sectoral Index', type: 'index', capTier: 'LARGE', lotSize: 30, isFO: true, aliases: ['bank', 'bank nifty', 'nifty bank', 'banknifty'] },
  { symbol: 'FINNIFTY', name: 'NIFTY Financial Services Index', sector: 'Financial Services', subIndustry: 'Sectoral Index', type: 'index', capTier: 'LARGE', lotSize: 60, isFO: true, aliases: ['fin nifty', 'financial services', 'finnifty'] },
  { symbol: 'MIDCPNIFTY', name: 'NIFTY Midcap Select Index', sector: 'Midcap', subIndustry: 'Benchmark', type: 'index', capTier: 'MID', lotSize: 120, isFO: true, aliases: ['midcap', 'midcap nifty', 'midcpnifty', 'nifty midcap'] },
  { symbol: 'SENSEX', name: 'BSE SENSEX 30 Benchmark Index', sector: 'Index', subIndustry: 'BSE Benchmark', type: 'index', capTier: 'LARGE', lotSize: 20, isFO: true, aliases: ['sensex', 'bse 30', 'bse sensex', 'bombay sensex'] },
  { symbol: 'BANKEX', name: 'BSE BANKEX Banking Index', sector: 'Banking', subIndustry: 'BSE Sectoral', type: 'index', capTier: 'LARGE', lotSize: 30, isFO: true, aliases: ['bankex', 'bse bankex'] },
  { symbol: 'NIFTYNXT50', name: 'NIFTY Next 50 (Junior Nifty)', sector: 'Index', subIndustry: 'Largecap Index', type: 'index', capTier: 'LARGE', lotSize: 25, isFO: true, aliases: ['junior nifty', 'nifty next 50', 'next 50'] },
  { symbol: 'NIFTYFPI', name: 'NIFTY FPI 150 Index', sector: 'Index', subIndustry: 'Foreign Portfolio Index', type: 'index', capTier: 'LARGE', lotSize: 1100, isFO: true, aliases: ['niftyfpi', 'nifty fpi', 'fpi 150'] },
  { symbol: 'NIFTY100', name: 'NIFTY 100 Index', sector: 'Index', subIndustry: 'Broad Market', type: 'index', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['nifty 100', 'top 100'] },
  { symbol: 'NIFTY200', name: 'NIFTY 200 Index', sector: 'Index', subIndustry: 'Broad Market', type: 'index', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['nifty 200'] },
  { symbol: 'NIFTY500', name: 'NIFTY 500 Broad Market Index', sector: 'Index', subIndustry: 'Broad Market', type: 'index', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['nifty 500', 'broad market'] },
  { symbol: 'NIFTYSMLCAP100', name: 'NIFTY Smallcap 100 Index', sector: 'Smallcap', subIndustry: 'Smallcap Index', type: 'index', capTier: 'SMALL', lotSize: null, isFO: false, aliases: ['smallcap 100', 'nifty smallcap'] },
  { symbol: 'INDIAVIX', name: 'India Volatility Index (VIX)', sector: 'Volatility', subIndustry: 'Fear Gauge', type: 'index', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['vix', 'india vix', 'volatility', 'fear index'] },

  // Sectoral Indices
  { symbol: 'NIFTYIT', name: 'NIFTY IT Software Index', sector: 'IT & Software', subIndustry: 'Sectoral Index', type: 'index', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['it', 'tech', 'software', 'nifty it', 'technology'] },
  { symbol: 'NIFTYAUTO', name: 'NIFTY Auto Sector Index', sector: 'Automobiles', subIndustry: 'Sectoral Index', type: 'index', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['auto', 'automobiles', 'nifty auto', 'cars', 'oem'] },
  { symbol: 'NIFTYPHARMA', name: 'NIFTY Pharma Healthcare Index', sector: 'Pharma & Healthcare', subIndustry: 'Sectoral Index', type: 'index', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['pharma', 'healthcare', 'nifty pharma', 'drugs'] },
  { symbol: 'NIFTYFMCG', name: 'NIFTY FMCG Consumer Goods Index', sector: 'FMCG', subIndustry: 'Sectoral Index', type: 'index', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['fmcg', 'consumer', 'nifty fmcg', 'staples'] },
  { symbol: 'NIFTYMETAL', name: 'NIFTY Metal & Mining Index', sector: 'Metals & Mining', subIndustry: 'Sectoral Index', type: 'index', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['metal', 'mining', 'steel', 'nifty metal', 'aluminium'] },
  { symbol: 'NIFTYREALTY', name: 'NIFTY Realty Real Estate Index', sector: 'Realty', subIndustry: 'Sectoral Index', type: 'index', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['realty', 'real estate', 'nifty realty', 'property'] },
  { symbol: 'NIFTYENERGY', name: 'NIFTY Energy Oil & Power Index', sector: 'Energy & Power', subIndustry: 'Sectoral Index', type: 'index', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['energy', 'oil', 'gas', 'power', 'nifty energy'] },
  { symbol: 'NIFTYPSU', name: 'NIFTY PSU Bank Index', sector: 'Banking', subIndustry: 'Sectoral Index', type: 'index', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['psu bank', 'sbi', 'pnb', 'nifty psu', 'public sector bank'] },
  { symbol: 'NIFTYPVTBANK', name: 'NIFTY Private Bank Index', sector: 'Banking', subIndustry: 'Sectoral Index', type: 'index', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['pvt bank', 'private bank', 'hdfc', 'icici'] },
  { symbol: 'NIFTYINFRA', name: 'NIFTY Infrastructure Index', sector: 'Infrastructure', subIndustry: 'Sectoral Index', type: 'index', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['infra', 'infrastructure', 'nifty infra'] },
  { symbol: 'NIFTYOILGAS', name: 'NIFTY Oil & Gas Index', sector: 'Oil & Gas', subIndustry: 'Sectoral Index', type: 'index', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['oil and gas', 'petroleum', 'nifty oil'] },
  { symbol: 'NIFTYCONSUMPTION', name: 'NIFTY India Consumption Index', sector: 'Consumption', subIndustry: 'Sectoral Index', type: 'index', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['consumption', 'retail', 'nifty consumption'] },
  { symbol: 'NIFTYMEDIA', name: 'NIFTY Media Entertainment Index', sector: 'Media', subIndustry: 'Sectoral Index', type: 'index', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['media', 'entertainment', 'nifty media'] },

  // Key Commodities & Crypto Benchmarks
  { symbol: 'CRUDEOIL', name: 'MCX Crude Oil Futures (₹/bbl)', sector: 'Commodities', subIndustry: 'Energy Futures', type: 'commodity', exchange: 'MCX', capTier: 'COMMODITY', lotSize: 100, isFO: true, aliases: ['crude', 'oil', 'crudeoil', 'brent', 'wti', 'energy'] },
  { symbol: 'GOLD', name: 'MCX Gold Futures (₹/10g)', sector: 'Commodities', subIndustry: 'Precious Metals', type: 'commodity', exchange: 'MCX', capTier: 'COMMODITY', lotSize: 100, isFO: true, aliases: ['gold', 'mcx gold', 'bullion', 'sona', 'goldm'] },
  { symbol: 'SILVER', name: 'MCX Silver Futures (₹/kg)', sector: 'Commodities', subIndustry: 'Precious Metals', type: 'commodity', exchange: 'MCX', capTier: 'COMMODITY', lotSize: 30, isFO: true, aliases: ['silver', 'mcx silver', 'bullion', 'chandi', 'silverm'] },
  { symbol: 'NATURALGAS', name: 'MCX Natural Gas Futures', sector: 'Commodities', subIndustry: 'Energy Futures', type: 'commodity', exchange: 'MCX', capTier: 'COMMODITY', lotSize: 1250, isFO: true, aliases: ['natgas', 'natural gas', 'gas'] },
  { symbol: 'BTC', name: 'Bitcoin Spot Benchmark ($ / USD)', sector: 'Crypto', subIndustry: 'Digital Assets', type: 'crypto', exchange: 'CRYPTO', capTier: 'CRYPTO', lotSize: 1, isFO: false, aliases: ['btc', 'bitcoin', 'crypto', 'btc-usd', 'btcusd', 'digital gold'] },

  // ─────────────────────────────────────────────────────────────
  // 2. NIFTY 50 & BLUECHIP EQUITIES (ALL CONSTITUENTS)
  // ─────────────────────────────────────────────────────────────
  { symbol: 'RELIANCE', name: 'Reliance Industries Ltd', sector: 'Energy & Power', subIndustry: 'Oil, Retail & Telecom', type: 'stock', capTier: 'LARGE', lotSize: 500, isFO: true, aliases: ['ril', 'mukesh ambani', 'jio', 'retail', 'petrochemicals'] },
  { symbol: 'TCS', name: 'Tata Consultancy Services Ltd', sector: 'IT & Software', subIndustry: 'IT Services & Consulting', type: 'stock', capTier: 'LARGE', lotSize: 225, isFO: true, aliases: ['tata consultancy', 'tata it', 'software'] },
  { symbol: 'HDFCBANK', name: 'HDFC Bank Ltd', sector: 'Banking', subIndustry: 'Universal Banking', type: 'stock', capTier: 'LARGE', lotSize: 650, isFO: true, aliases: ['hdfc', 'hdfc bank', 'housing development'] },
  { symbol: 'INFY', name: 'Infosys Ltd', sector: 'IT & Software', subIndustry: 'IT Services & Consulting', type: 'stock', capTier: 'LARGE', lotSize: 400, isFO: true, aliases: ['infosys', 'infy', 'narayana murthy'] },
  { symbol: 'ICICIBANK', name: 'ICICI Bank Ltd', sector: 'Banking', subIndustry: 'Universal Banking', type: 'stock', capTier: 'LARGE', lotSize: 700, isFO: true, aliases: ['icici', 'icici bank', 'sandeep bakhshi'] },
  { symbol: 'BHARTIARTL', name: 'Bharti Airtel Ltd', sector: 'Telecom', subIndustry: '5G & Data Telecom', type: 'stock', capTier: 'LARGE', lotSize: 475, isFO: true, aliases: ['airtel', 'bharti', 'sunil mittal', '5g'] },
  { symbol: 'SBIN', name: 'State Bank of India', sector: 'Banking', subIndustry: 'PSU Banking Leader', type: 'stock', capTier: 'LARGE', lotSize: 750, isFO: true, aliases: ['sbi', 'state bank', 'state bank of india'] },
  { symbol: 'ITC', name: 'ITC Ltd', sector: 'FMCG', subIndustry: 'Cigarettes, FMCG & Hotels', type: 'stock', capTier: 'LARGE', lotSize: 1725, isFO: true, aliases: ['itc', 'hotels', 'paperboard', 'sunfeast', 'bingo'] },
  { symbol: 'LT', name: 'Larsen & Toubro Ltd', sector: 'Infrastructure', subIndustry: 'EPC Engineering', type: 'stock', capTier: 'LARGE', lotSize: 175, isFO: true, aliases: ['l&t', 'larsen', 'infra', 'engineering', 'defense'] },
  { symbol: 'HINDUNILVR', name: 'Hindustan Unilever Ltd', sector: 'FMCG', subIndustry: 'Home & Personal Care', type: 'stock', capTier: 'LARGE', lotSize: 300, isFO: true, aliases: ['hul', 'unilever', 'surf excel', 'dove', 'lux'] },
  { symbol: 'KOTAKBANK', name: 'Kotak Mahindra Bank Ltd', sector: 'Banking', subIndustry: 'Universal Banking', type: 'stock', capTier: 'LARGE', lotSize: 2000, isFO: true, aliases: ['kotak', 'uday kotak', 'kotak 811'] },
  { symbol: 'AXISBANK', name: 'Axis Bank Ltd', sector: 'Banking', subIndustry: 'Universal Banking', type: 'stock', capTier: 'LARGE', lotSize: 625, isFO: true, aliases: ['axis', 'axis bank', 'amitabh chaudhry'] },
  { symbol: 'BAJFINANCE', name: 'Bajaj Finance Ltd', sector: 'Financial Services', subIndustry: 'Consumer & SME Lending', type: 'stock', capTier: 'LARGE', lotSize: 750, isFO: true, aliases: ['bajaj fin', 'consumer finance', 'emi card', 'lending'] },
  { symbol: 'BAJAJFINSV', name: 'Bajaj Finserv Ltd', sector: 'Financial Services', subIndustry: 'Insurance & Holding', type: 'stock', capTier: 'LARGE', lotSize: 300, isFO: true, aliases: ['bajaj finserv', 'finserv', 'allianz', 'life insurance'] },
  { symbol: 'BAJAJ-AUTO', name: 'Bajaj Auto Ltd (2W, 3W & Chetak EV)', sector: 'Automobiles', subIndustry: '2-Wheelers & 3-Wheelers', type: 'stock', capTier: 'LARGE', lotSize: 75, isFO: true, aliases: ['bajaj', 'bajaj auto', 'bajaj-auto', 'bajaj_auto', 'bajajauto', 'pulsar', 'chetak', 'triumph', 'ktm', '2-wheeler'] },
  { symbol: 'MARUTI', name: 'Maruti Suzuki India Ltd', sector: 'Automobiles', subIndustry: 'Passenger Cars (4W)', type: 'stock', capTier: 'LARGE', lotSize: 50, isFO: true, aliases: ['maruti suzuki', 'cars', 'suzuki', 'swift', 'brezza'] },
  { symbol: 'ASIANPAINT', name: 'Asian Paints Ltd', sector: 'Consumption', subIndustry: 'Decorative Paints', type: 'stock', capTier: 'LARGE', lotSize: 250, isFO: true, aliases: ['asian paints', 'paints', 'royale', 'apex'] },
  { symbol: 'TITAN', name: 'Titan Company Ltd', sector: 'Consumption', subIndustry: 'Tanishq & Lifestyle', type: 'stock', capTier: 'LARGE', lotSize: 175, isFO: true, aliases: ['titan', 'tanishq', 'watches', 'fastrack', 'caratlane'] },
  { symbol: 'M&M', name: 'Mahindra & Mahindra Ltd', sector: 'Automobiles', subIndustry: 'SUVs & Farm Equipment', type: 'stock', capTier: 'LARGE', lotSize: 200, isFO: true, aliases: ['mahindra', 'm&m', 'suv', 'thar', 'scorpio', 'xuv700', 'tractors'] },
  { symbol: 'SUNPHARMA', name: 'Sun Pharmaceutical Industries Ltd', sector: 'Pharma & Healthcare', subIndustry: 'Global Formulations & API', type: 'stock', capTier: 'LARGE', lotSize: 350, isFO: true, aliases: ['sun pharma', 'dilip shanghvi', 'generics'] },
  { symbol: 'TMPV', name: 'Tata Motors Passenger Vehicles Ltd (EV & JLR)', sector: 'Automobiles', subIndustry: 'Commercial & Passenger EV', type: 'stock', capTier: 'LARGE', lotSize: 1600, isFO: true, aliases: ['tatamotors', 'tata motors', 'tmpv', 'jlr', 'ev', 'nexon', 'harrier', 'safari'] },
  { symbol: 'TMCV', name: 'Tata Motors Commercial Vehicles Ltd', sector: 'Automobiles', subIndustry: 'Commercial Vehicles & Trucks', type: 'stock', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['tmcv', 'tata motors cv', 'tata commercial vehicles', 'trucks', 'prima'] },
  { symbol: 'NTPC', name: 'NTPC Ltd', sector: 'Energy & Power', subIndustry: 'Thermal & Green Power', type: 'stock', capTier: 'LARGE', lotSize: 1500, isFO: true, aliases: ['ntpc', 'power', 'thermal', 'green power'] },
  { symbol: 'ONGC', name: 'Oil and Natural Gas Corporation Ltd', sector: 'Oil & Gas', subIndustry: 'Upstream Crude & Gas', type: 'stock', capTier: 'LARGE', lotSize: 2250, isFO: true, aliases: ['ongc', 'crude oil', 'upstream', 'natural gas'] },
  { symbol: 'POWERGRID', name: 'Power Grid Corporation of India Ltd', sector: 'Energy & Power', subIndustry: 'Inter-State Grid Transmission', type: 'stock', capTier: 'LARGE', lotSize: 1900, isFO: true, aliases: ['powergrid', 'grid', 'transmission'] },
  { symbol: 'ADANIENT', name: 'Adani Enterprises Ltd', sector: 'Metals & Mining', subIndustry: 'Incubator & Airports', type: 'stock', capTier: 'LARGE', lotSize: 309, isFO: true, aliases: ['adani ent', 'gautam adani', 'airports', 'green hydrogen'] },
  { symbol: 'ADANIPORTS', name: 'Adani Ports and Special Economic Zone Ltd', sector: 'Infrastructure', subIndustry: 'Commercial Seaports', type: 'stock', capTier: 'LARGE', lotSize: 475, isFO: true, aliases: ['adani ports', 'mundra', 'logistics', 'ports'] },
  { symbol: 'TATASTEEL', name: 'Tata Steel Ltd', sector: 'Metals & Mining', subIndustry: 'Integrated Steel Producer', type: 'stock', capTier: 'LARGE', lotSize: 2750, isFO: true, aliases: ['tata steel', 'steel', 'jamshedpur', 'corus'] },
  { symbol: 'COALINDIA', name: 'Coal India Ltd', sector: 'Energy & Power', subIndustry: 'Fossil Fuels & Mining', type: 'stock', capTier: 'LARGE', lotSize: 1350, isFO: true, aliases: ['coal', 'cil', 'coal india'] },
  { symbol: 'ULTRACEMCO', name: 'UltraTech Cement Ltd', sector: 'Infrastructure', subIndustry: 'Grey Cement Market Leader', type: 'stock', capTier: 'LARGE', lotSize: 50, isFO: true, aliases: ['ultratech', 'aditya birla', 'cement'] },
  { symbol: 'JSWSTEEL', name: 'JSW Steel Ltd', sector: 'Metals & Mining', subIndustry: 'Steel Manufacturing', type: 'stock', capTier: 'LARGE', lotSize: 675, isFO: true, aliases: ['jsw', 'sajjan jindal', 'steel'] },
  { symbol: 'GRASIM', name: 'Grasim Industries Ltd', sector: 'Infrastructure', subIndustry: 'VSF, Chemicals & Paints', type: 'stock', capTier: 'LARGE', lotSize: 250, isFO: true, aliases: ['grasim', 'birla opus', 'paints', 'vsf'] },
  { symbol: 'HEROMOTOCO', name: 'Hero MotoCorp Ltd', sector: 'Automobiles', subIndustry: 'Entry & Commuter 2-Wheelers', type: 'stock', capTier: 'LARGE', lotSize: 150, isFO: true, aliases: ['hero', 'hero motocorp', 'splendor', 'vida ev'] },
  { symbol: 'EICHERMOT', name: 'Eicher Motors Ltd (Royal Enfield)', sector: 'Automobiles', subIndustry: 'Premium Motorcycles & VECV', type: 'stock', capTier: 'LARGE', lotSize: 100, isFO: true, aliases: ['royal enfield', 'bullet', 'eicher', 'hunter', 'classic 350'] },
  { symbol: 'HCLTECH', name: 'HCL Technologies Ltd', sector: 'IT & Software', subIndustry: 'Digital Engineering & Cloud', type: 'stock', capTier: 'LARGE', lotSize: 400, isFO: true, aliases: ['hcl', 'shiv nadar', 'software'] },
  { symbol: 'WIPRO', name: 'Wipro Ltd', sector: 'IT & Software', subIndustry: 'IT Consulting & Outsourcing', type: 'stock', capTier: 'LARGE', lotSize: 3000, isFO: true, aliases: ['wipro', 'azim premji', 'software'] },
  { symbol: 'TECHM', name: 'Tech Mahindra Ltd', sector: 'IT & Software', subIndustry: 'Telecom 5G Software', type: 'stock', capTier: 'LARGE', lotSize: 1200, isFO: true, aliases: ['tech mahindra', 'techm', 'telecom software'] },
  { symbol: 'APOLLOHOSP', name: 'Apollo Hospitals Enterprise Ltd', sector: 'Pharma & Healthcare', subIndustry: 'Multi-Specialty & Apollo 24/7', type: 'stock', capTier: 'LARGE', lotSize: 125, isFO: true, aliases: ['apollo', 'apollo hospitals', 'pharmacy', 'health'] },
  { symbol: 'DRREDDY', name: 'Dr. Reddys Laboratories Ltd', sector: 'Pharma & Healthcare', subIndustry: 'Generics & Oncology', type: 'stock', capTier: 'LARGE', lotSize: 625, isFO: true, aliases: ['dr reddy', 'dr reddys', 'biosimilars'] },
  { symbol: 'CIPLA', name: 'Cipla Ltd', sector: 'Pharma & Healthcare', subIndustry: 'Respiratory & Inhalation', type: 'stock', capTier: 'LARGE', lotSize: 425, isFO: true, aliases: ['cipla', 'respiratory', 'inhalers'] },
  { symbol: 'TRENT', name: 'Trent Ltd (Westside & Zudio)', sector: 'Consumption', subIndustry: 'Apparel & Fast Fashion', type: 'stock', capTier: 'LARGE', lotSize: 225, isFO: true, aliases: ['zudio', 'westside', 'tata retail', 'star bazaar'] },
  { symbol: 'BEL', name: 'Bharat Electronics Ltd', sector: 'Infrastructure', subIndustry: 'Radars, Sonar & Avionics', type: 'stock', capTier: 'LARGE', lotSize: 1425, isFO: true, aliases: ['defense', 'radars', 'bharat elec', 'defence psu'] },
  { symbol: 'HAL', name: 'Hindustan Aeronautics Ltd', sector: 'Infrastructure', subIndustry: 'Fighter Jets & Helicopters', type: 'stock', capTier: 'LARGE', lotSize: 150, isFO: true, aliases: ['tejas', 'fighter jets', 'defense', 'hal', 'aerospace'] },
  { symbol: 'ETERNAL', name: 'Eternal Ltd (formerly Zomato & Blinkit)', sector: 'Consumption', subIndustry: 'Q-Commerce & Food Delivery', type: 'stock', capTier: 'LARGE', lotSize: 2425, isFO: true, aliases: ['zomato', 'blinkit', 'eternal', 'food delivery', 'q-commerce', 'deepinder goyal'] },
  { symbol: 'NESTLEIND', name: 'Nestle India Ltd', sector: 'FMCG', subIndustry: 'Maggi, Infant & Dairy Food', type: 'stock', capTier: 'LARGE', lotSize: 500, isFO: true, aliases: ['nestle', 'maggi', 'nescafe', 'kitkat'] },
  { symbol: 'BRITANNIA', name: 'Britannia Industries Ltd', sector: 'FMCG', subIndustry: 'Biscuits & Dairy', type: 'stock', capTier: 'LARGE', lotSize: 125, isFO: true, aliases: ['britannia', 'good day', 'biscuits'] },
  { symbol: 'DIVISLAB', name: 'Divis Laboratories Ltd', sector: 'Pharma & Healthcare', subIndustry: 'Custom Synthesis & CDMO', type: 'stock', capTier: 'LARGE', lotSize: 100, isFO: true, aliases: ['divis', 'custom synthesis', 'cdmo', 'api'] },
  { symbol: 'HINDALCO', name: 'Hindalco Industries Ltd (Novelis)', sector: 'Metals & Mining', subIndustry: 'Aluminium & Copper Rolling', type: 'stock', capTier: 'LARGE', lotSize: 700, isFO: true, aliases: ['hindalco', 'novelis', 'aluminium', 'aditya birla'] },
  { symbol: 'BPCL', name: 'Bharat Petroleum Corporation Ltd', sector: 'Oil & Gas', subIndustry: 'Downstream Fuel Marketing', type: 'stock', capTier: 'LARGE', lotSize: 1975, isFO: true, aliases: ['bpcl', 'refinery', 'petrol pump', 'fuel'] },
  { symbol: 'SHRIRAMFIN', name: 'Shriram Finance Ltd', sector: 'Financial Services', subIndustry: 'Commercial Vehicle Lending', type: 'stock', capTier: 'LARGE', lotSize: 825, isFO: true, aliases: ['shriram', 'cv loans', 'truck financing'] },
  { symbol: 'TATACONSUM', name: 'Tata Consumer Products Ltd', sector: 'FMCG', subIndustry: 'Tea, Salt & Packaged Foods', type: 'stock', capTier: 'LARGE', lotSize: 550, isFO: true, aliases: ['tata tea', 'tata salt', 'sampann', 'starbucks'] },
  { symbol: 'INDUSINDBK', name: 'IndusInd Bank Ltd', sector: 'Banking', subIndustry: 'Vehicle & SME Banking', type: 'stock', capTier: 'LARGE', lotSize: 700, isFO: true, aliases: ['indusind', 'hinduja', 'indusind bank'] },

  // ─────────────────────────────────────────────────────────────
  // 3. F&O DERIVATIVE UNIVERSE & HIGH-MOMENTUM LEADERS
  // ─────────────────────────────────────────────────────────────
  { symbol: 'PREMIERENE', name: 'Premier Energies Ltd', sector: 'Energy & Power', subIndustry: 'Solar Cells & Modules', type: 'stock', capTier: 'MID', lotSize: 650, isFO: true, aliases: ['premier', 'premierene', 'premier energies', 'solar cell', 'solar module'] },
  { symbol: 'WAAREEENER', name: 'Waaree Energies Ltd', sector: 'Energy & Power', subIndustry: 'Solar PV Modules & Green Hydrogen', type: 'stock', capTier: 'LARGE', lotSize: 175, isFO: true, aliases: ['waaree', 'waaree energies', 'waareeener', 'solar pv', 'renewable'] },
  { symbol: 'HYUNDAI', name: 'Hyundai Motor India Ltd', sector: 'Automobiles', subIndustry: 'Passenger Cars (4W)', type: 'stock', capTier: 'LARGE', lotSize: 275, isFO: true, aliases: ['hyundai', 'creta', 'venue', 'i20', 'hyundai motor'] },
  { symbol: 'ATHERENERG', name: 'Ather Energy Ltd', sector: 'Automobiles', subIndustry: 'Electric 2-Wheelers & Smart EV', type: 'stock', capTier: 'MID', lotSize: 375, isFO: true, aliases: ['ather', 'ather energy', 'ather 450x', 'rizta', 'electric scooter'] },
  { symbol: 'SAGILITY', name: 'Sagility India Ltd', sector: 'IT & Software', subIndustry: 'US Healthcare Payer & Provider Tech', type: 'stock', capTier: 'MID', lotSize: 12000, isFO: true, aliases: ['sagility', 'healthcare bpo', 'us healthcare'] },
  { symbol: 'KFINTECH', name: 'KFin Technologies Ltd', sector: 'Financial Services', subIndustry: 'RTA & Asset Management Platforms', type: 'stock', capTier: 'MID', lotSize: 575, isFO: true, aliases: ['kfin', 'kfintech', 'rta', 'mutual fund operations'] },
  { symbol: 'KALYANKJIL', name: 'Kalyan Jewellers India Ltd', sector: 'Consumption', subIndustry: 'Retail Jewellery & Candere', type: 'stock', capTier: 'MID', lotSize: 1350, isFO: true, aliases: ['kalyan', 'kalyankjil', 'kalyan jewellers', 'candere', 'gold jewellery'] },
  { symbol: 'PGEL', name: 'PG Electroplast Ltd', sector: 'Infrastructure', subIndustry: 'Consumer Electronics & RAC Manufacturing', type: 'stock', capTier: 'MID', lotSize: 950, isFO: true, aliases: ['pgel', 'pg electroplast', 'ems', 'air conditioning', 'contract manufacturing'] },
  { symbol: 'ABB', name: 'ABB India Ltd', sector: 'Infrastructure', subIndustry: 'Industrial Automation & Electrification', type: 'stock', capTier: 'LARGE', lotSize: 125, isFO: true, aliases: ['abb', 'robotics', 'automation'] },
  { symbol: 'SIEMENS', name: 'Siemens Ltd', sector: 'Infrastructure', subIndustry: 'Energy Grid & Industrial Software', type: 'stock', capTier: 'LARGE', lotSize: 175, isFO: true, aliases: ['siemens', 'grid', 'locomotives'] },
  { symbol: 'POLYCAB', name: 'Polycab India Ltd', sector: 'Infrastructure', subIndustry: 'Cables, Wires & Fast Moving Electrical', type: 'stock', capTier: 'LARGE', lotSize: 125, isFO: true, aliases: ['polycab', 'cables', 'wires'] },
  { symbol: 'KEI', name: 'KEI Industries Ltd', sector: 'Infrastructure', subIndustry: 'EHV & Power Cables', type: 'stock', capTier: 'MID', lotSize: 175, isFO: true, aliases: ['kei', 'cables', 'wires'] },
  { symbol: 'DIXON', name: 'Dixon Technologies (India) Ltd', sector: 'IT & Software', subIndustry: 'Smartphones & Consumer Electronics', type: 'stock', capTier: 'LARGE', lotSize: 50, isFO: true, aliases: ['dixon', 'ems', 'smartphones', 'pli', 'electronics'] },
  { symbol: 'KAYNES', name: 'Kaynes Technology India Ltd', sector: 'IT & Software', subIndustry: 'Aerospace, Defense & OSAT Semiconductor', type: 'stock', capTier: 'MID', lotSize: 150, isFO: true, aliases: ['kaynes', 'semiconductor', 'osat', 'ems'] },
  { symbol: 'COFORGE', name: 'Coforge Ltd', sector: 'IT & Software', subIndustry: 'Travel & BFSI IT Solutions', type: 'stock', capTier: 'MID', lotSize: 475, isFO: true, aliases: ['coforge', 'midcap it', 'travel tech'] },
  { symbol: 'PERSISTENT', name: 'Persistent Systems Ltd', sector: 'IT & Software', subIndustry: 'AI, Cloud & Health Tech', type: 'stock', capTier: 'MID', lotSize: 125, isFO: true, aliases: ['persistent', 'cloud', 'ai tech'] },
  { symbol: 'KPITTECH', name: 'KPIT Technologies Ltd', sector: 'IT & Software', subIndustry: 'Software Defined Vehicles & EV', type: 'stock', capTier: 'MID', lotSize: 775, isFO: true, aliases: ['kpit', 'autonomous software', 'sdv'] },
  { symbol: 'TATAELXSI', name: 'Tata Elxsi Ltd', sector: 'IT & Software', subIndustry: 'ER&D & Healthcare Design', type: 'stock', capTier: 'MID', lotSize: 125, isFO: true, aliases: ['elxsi', 'ev design', 'embedded'] },
  { symbol: 'TATATECH', name: 'Tata Technologies Ltd', sector: 'IT & Software', subIndustry: 'OEM Product Engineering', type: 'stock', capTier: 'MID', lotSize: 500, isFO: true, aliases: ['tata tech', 'engineering'] },
  { symbol: 'OFSS', name: 'Oracle Financial Services Software', sector: 'IT & Software', subIndustry: 'Banking Software Products', type: 'stock', capTier: 'LARGE', lotSize: 50, isFO: true, aliases: ['oracle', 'ofss', 'flexcube'] },
  { symbol: 'MPHASIS', name: 'Mphasis Ltd', sector: 'IT & Software', subIndustry: 'Direct BFSI Cloud Solutions', type: 'stock', capTier: 'MID', lotSize: 275, isFO: true, aliases: ['mphasis', 'blackstone'] },
  { symbol: 'LTIM', name: 'LTIMindtree Ltd', sector: 'IT & Software', subIndustry: 'Digital Transformation', type: 'stock', capTier: 'LARGE', lotSize: 150, isFO: true, aliases: ['ltimindtree', 'mindtree', 'lti'] },
  { symbol: 'LTTS', name: 'L&T Technology Services Ltd', sector: 'IT & Software', subIndustry: 'Plant & Telecom Engineering', type: 'stock', capTier: 'MID', lotSize: 100, isFO: true, aliases: ['ltts', 'engineering services'] },

  // Exchanges & Brokerages
  { symbol: 'BSE', name: 'BSE Ltd (Bombay Stock Exchange)', sector: 'Financial Services', subIndustry: 'Derivatives & Equity Exchange', type: 'stock', capTier: 'MID', lotSize: 200, isFO: true, aliases: ['bombay stock exchange', 'derivatives', 'bse'] },
  { symbol: 'MCX', name: 'Multi Commodity Exchange of India Ltd', sector: 'Financial Services', subIndustry: 'Gold & Crude Futures Platform', type: 'stock', capTier: 'MID', lotSize: 225, isFO: true, aliases: ['gold crude exchange', 'mcx', 'commodity exchange'] },
  { symbol: 'CDSL', name: 'Central Depository Services (India) Ltd', sector: 'Financial Services', subIndustry: 'Demat Account Depository', type: 'stock', capTier: 'MID', lotSize: 475, isFO: true, aliases: ['demat accounts', 'cdsl', 'depository'] },
  { symbol: 'ANGELONE', name: 'Angel One Ltd', sector: 'Financial Services', subIndustry: 'Discount Retail Brokerage', type: 'stock', capTier: 'MID', lotSize: 2500, isFO: true, aliases: ['angel broking', 'retail broker', 'angelone'] },
  { symbol: 'JIOFIN', name: 'Jio Financial Services Ltd', sector: 'Financial Services', subIndustry: 'BlackRock JV & Lending', type: 'stock', capTier: 'LARGE', lotSize: 2350, isFO: true, aliases: ['blackrock jio', 'jio fin', 'jfs'] },
  { symbol: 'HDFCAMC', name: 'HDFC Asset Management Co Ltd', sector: 'Financial Services', subIndustry: 'Mutual Funds & Wealth', type: 'stock', capTier: 'LARGE', lotSize: 300, isFO: true, aliases: ['hdfc mutual fund', 'hdfc amc'] },

  // Defence & Shipbuilding
  { symbol: 'MAZDOCK', name: 'Mazagon Dock Shipbuilders Ltd', sector: 'Infrastructure', subIndustry: 'Submarines & Stealth Frigates', type: 'stock', capTier: 'MID', lotSize: 225, isFO: true, aliases: ['submarines', 'warships', 'defense', 'mazagon'] },
  { symbol: 'COCHINSHIP', name: 'Cochin Shipyard Ltd', sector: 'Infrastructure', subIndustry: 'Aircraft Carriers & Ship Repair', type: 'stock', capTier: 'MID', lotSize: 400, isFO: true, aliases: ['aircraft carrier', 'vikrant', 'cochin ship'] },
  { symbol: 'BDL', name: 'Bharat Dynamics Ltd', sector: 'Infrastructure', subIndustry: 'Akash Missiles & Torpedoes', type: 'stock', capTier: 'MID', lotSize: 425, isFO: true, aliases: ['missiles', 'akash missile', 'bdl'] },
  { symbol: 'DATAPATTNS', name: 'Data Patterns (India) Ltd', sector: 'Infrastructure', subIndustry: 'Radars & Electronic Warfare', type: 'stock', capTier: 'SMALL', lotSize: 125, isFO: true, aliases: ['data patterns', 'radars', 'defense electronics'] },
  { symbol: 'ZENTEC', name: 'Zen Technologies Ltd', sector: 'Infrastructure', subIndustry: 'Anti-Drone & Combat Simulators', type: 'stock', capTier: 'SMALL', lotSize: null, isFO: false, aliases: ['zen tech', 'anti-drone', 'simulators'] },
  { symbol: 'SOLARINDS', name: 'Solar Industries India Ltd', sector: 'Infrastructure', subIndustry: 'Pinaka Rockets & Drones', type: 'stock', capTier: 'LARGE', lotSize: 25, isFO: true, aliases: ['solar industries', 'pinaka rockets', 'explosives'] },

  // Green Energy, Power & Utilities
  { symbol: 'SUZLON', name: 'Suzlon Energy Ltd', sector: 'Energy & Power', subIndustry: 'Wind Turbines (WTG)', type: 'stock', capTier: 'MID', lotSize: 12700, isFO: true, aliases: ['wind turbine', 'green energy', 'suzlon'] },
  { symbol: 'INOXWIND', name: 'Inox Wind Ltd', sector: 'Energy & Power', subIndustry: 'Wind Turbine Generator Systems', type: 'stock', capTier: 'MID', lotSize: 6400, isFO: true, aliases: ['inox wind', 'wind energy'] },
  { symbol: 'IREDA', name: 'Indian Renewable Energy Development Agency', sector: 'Financial Services', subIndustry: 'Solar & Wind Project Loans', type: 'stock', capTier: 'MID', lotSize: null, isFO: false, aliases: ['solar financing', 'green nbfc', 'ireda'] },
  { symbol: 'PFC', name: 'Power Finance Corporation Ltd', sector: 'Financial Services', subIndustry: 'Power Infrastructure Financing', type: 'stock', capTier: 'LARGE', lotSize: 1300, isFO: true, aliases: ['power finance', 'pfc'] },
  { symbol: 'RECLTD', name: 'REC Ltd', sector: 'Financial Services', subIndustry: 'Rural Electrification & Renewables', type: 'stock', capTier: 'LARGE', lotSize: 1575, isFO: true, aliases: ['rural electrification', 'rec'] },
  { symbol: 'TATAPOWER', name: 'Tata Power Company Ltd', sector: 'Energy & Power', subIndustry: 'Generation, Solar & EV Charging', type: 'stock', capTier: 'LARGE', lotSize: 1450, isFO: true, aliases: ['tata power', 'ev charging', 'solar rooftop'] },
  { symbol: 'ADANIGREEN', name: 'Adani Green Energy Ltd', sector: 'Energy & Power', subIndustry: 'Khavda Mega Solar & Wind Parks', type: 'stock', capTier: 'LARGE', lotSize: 600, isFO: true, aliases: ['adani green', 'solar park'] },
  { symbol: 'ADANIPOWER', name: 'Adani Power Ltd', sector: 'Energy & Power', subIndustry: 'Merchant Power Generation', type: 'stock', capTier: 'LARGE', lotSize: 3550, isFO: true, aliases: ['adani power', 'thermal'] },
  { symbol: 'NHPC', name: 'NHPC Ltd', sector: 'Energy & Power', subIndustry: 'Hydropower Generation', type: 'stock', capTier: 'MID', lotSize: 6950, isFO: true, aliases: ['hydro', 'nhpc'] },
  { symbol: 'TORNTPOWER', name: 'Torrent Power Ltd', sector: 'Energy & Power', subIndustry: 'Generation & Distribution', type: 'stock', capTier: 'MID', lotSize: 375, isFO: true, aliases: ['torrent power'] },
  { symbol: 'CGPOWER', name: 'CG Power and Industrial Solutions Ltd', sector: 'Infrastructure', subIndustry: 'Transformers, Motors & OSAT Semi', type: 'stock', capTier: 'LARGE', lotSize: 850, isFO: true, aliases: ['cg power', 'murugappa', 'semiconductor'] },
  { symbol: 'BHEL', name: 'Bharat Heavy Electricals Ltd', sector: 'Infrastructure', subIndustry: 'Thermal Turbines & Locomotives', type: 'stock', capTier: 'LARGE', lotSize: 2625, isFO: true, aliases: ['bhel', 'turbines', 'power equipment'] },

  // Railways & Infrastructure
  { symbol: 'RVNL', name: 'Rail Vikas Nigam Ltd', sector: 'Infrastructure', subIndustry: 'Vande Bharat & Rail Track Laying', type: 'stock', capTier: 'MID', lotSize: 1925, isFO: true, aliases: ['railway', 'vande bharat', 'rail vikas', 'rvnl'] },
  { symbol: 'IRFC', name: 'Indian Railway Finance Corporation', sector: 'Financial Services', subIndustry: 'Rolling Stock Financing', type: 'stock', capTier: 'LARGE', lotSize: 5425, isFO: true, aliases: ['irfc', 'railway finance'] },
  { symbol: 'IRCTC', name: 'Indian Railway Catering and Tourism Corp', sector: 'Infrastructure', subIndustry: 'Train Ticketing & Catering Monopoly', type: 'stock', capTier: 'MID', lotSize: 625, isFO: true, aliases: ['irctc', 'rail ticketing', 'catering'] },
  { symbol: 'TITAGARH', name: 'Titagarh Rail Systems Ltd', sector: 'Infrastructure', subIndustry: 'Vande Bharat Coaches & Freight Wagons', type: 'stock', capTier: 'MID', lotSize: null, isFO: false, aliases: ['titagarh', 'rail wagons', 'metro coaches'] },
  { symbol: 'JUPITERWAG', name: 'Jupiter Wagons Ltd', sector: 'Infrastructure', subIndustry: 'Railway Wagons & Braking Systems', type: 'stock', capTier: 'SMALL', lotSize: null, isFO: false, aliases: ['jupiter wagons', 'freight wagons'] },
  { symbol: 'RAILTEL', name: 'RailTel Corporation of India Ltd', sector: 'Telecom', subIndustry: 'Optic Fiber & Station Wi-Fi', type: 'stock', capTier: 'SMALL', lotSize: null, isFO: false, aliases: ['railtel', 'rail telecom'] },

  // Real Estate & Construction
  { symbol: 'DLF', name: 'DLF Ltd', sector: 'Realty', subIndustry: 'Gurgaon Luxury & Commercial Leases', type: 'stock', capTier: 'LARGE', lotSize: 950, isFO: true, aliases: ['dlf', 'gurgaon luxury', 'real estate', 'camilia', 'realty'] },
  { symbol: 'GODREJPROP', name: 'Godrej Properties Ltd', sector: 'Realty', subIndustry: 'Pan-India Premium Housing', type: 'stock', capTier: 'MID', lotSize: 325, isFO: true, aliases: ['godrej', 'real estate', 'godrej properties', 'realty'] },
  { symbol: 'OBEROIRLTY', name: 'Oberoi Realty Ltd', sector: 'Realty', subIndustry: 'Mumbai High-End Developments', type: 'stock', capTier: 'MID', lotSize: 350, isFO: true, aliases: ['oberoi', 'mumbai residential', 'luxury flats', 'realty'] },
  { symbol: 'PRESTIGE', name: 'Prestige Estates Projects Ltd', sector: 'Realty', subIndustry: 'Bengaluru & Mumbai High-Rises', type: 'stock', capTier: 'MID', lotSize: 450, isFO: true, aliases: ['prestige', 'real estate', 'realty', 'prestige estates'] },
  { symbol: 'LODHA', name: 'Macrotech Developers Ltd (Lodha)', sector: 'Realty', subIndustry: 'Luxury & Commercial Real Estate', type: 'stock', capTier: 'LARGE', lotSize: 625, isFO: true, aliases: ['lodha', 'macrotech', 'realty'] },
  { symbol: 'BRIGADE', name: 'Brigade Enterprises Ltd', sector: 'Realty', subIndustry: 'South India Residential & Tech Parks', type: 'stock', capTier: 'MID', lotSize: 475, isFO: true, aliases: ['brigade', 'realty'] },
  { symbol: 'SOBHA', name: 'Sobha Ltd', sector: 'Realty', subIndustry: 'Contractual & Residential Housing', type: 'stock', capTier: 'SMALL', lotSize: 325, isFO: true, aliases: ['sobha', 'realty'] },
  { symbol: 'CENTURYTEX', name: 'Century Textiles and Industries Ltd', sector: 'Realty', subIndustry: 'Birla Estates Real Estate', type: 'stock', capTier: 'MID', lotSize: 225, isFO: true, aliases: ['century', 'centurytex', 'birla estates', 'realty'] },
  { symbol: 'SIGNATURE', name: 'Signatureglobal (India) Ltd', sector: 'Realty', subIndustry: 'NCR Mid-Income Housing', type: 'stock', capTier: 'SMALL', lotSize: null, isFO: false, aliases: ['signature', 'signatureglobal', 'realty'] },
  { symbol: 'SUNTECK', name: 'Sunteck Realty Ltd', sector: 'Realty', subIndustry: 'Mumbai Luxury & Premium Housing', type: 'stock', capTier: 'SMALL', lotSize: null, isFO: false, aliases: ['sunteck', 'realty'] },
  { symbol: 'PURVA', name: 'Puravankara Ltd', sector: 'Realty', subIndustry: 'South & West India Housing', type: 'stock', capTier: 'SMALL', lotSize: null, isFO: false, aliases: ['purva', 'puravankara', 'realty'] },
  { symbol: 'PHOENIXLTD', name: 'The Phoenix Mills Ltd', sector: 'Realty', subIndustry: 'Commercial Malls & Retail Leases', type: 'stock', capTier: 'MID', lotSize: 350, isFO: true, aliases: ['phoenix mall', 'malls', 'realty'] },

  // Banking & Financial Midcaps
  { symbol: 'FEDERALBNK', name: 'The Federal Bank Ltd', sector: 'Banking', subIndustry: 'South India & Fintech Partnerships', type: 'stock', capTier: 'MID', lotSize: 2500, isFO: true, aliases: ['federal bank', 'fintech bank'] },
  { symbol: 'IDFCFIRSTB', name: 'IDFC First Bank Ltd', sector: 'Banking', subIndustry: 'Retail CASA & Digital Lending', type: 'stock', capTier: 'MID', lotSize: 9275, isFO: true, aliases: ['idfc bank', 'vaidyanathan', 'idfc first'] },
  { symbol: 'AUBANK', name: 'AU Small Finance Bank Ltd', sector: 'Banking', subIndustry: 'Retail High-Growth SFB', type: 'stock', capTier: 'MID', lotSize: 500, isFO: true, aliases: ['au bank', 'au small finance'] },
  { symbol: 'BANKBARODA', name: 'Bank of Baroda', sector: 'Banking', subIndustry: 'Tier-1 PSU Banking', type: 'stock', capTier: 'LARGE', lotSize: 2925, isFO: true, aliases: ['bob', 'bank of baroda'] },
  { symbol: 'PNB', name: 'Punjab National Bank', sector: 'Banking', subIndustry: 'Tier-1 PSU Banking', type: 'stock', capTier: 'LARGE', lotSize: 8000, isFO: true, aliases: ['pnb', 'punjab national bank'] },
  { symbol: 'CANBK', name: 'Canara Bank', sector: 'Banking', subIndustry: 'PSU Banking & Can Fin', type: 'stock', capTier: 'LARGE', lotSize: 6750, isFO: true, aliases: ['canara bank', 'canbk'] },
  { symbol: 'UNIONBANK', name: 'Union Bank of India', sector: 'Banking', subIndustry: 'PSU Banking', type: 'stock', capTier: 'LARGE', lotSize: 4425, isFO: true, aliases: ['union bank', 'ubi'] },
  { symbol: 'CHOLAFIN', name: 'Cholamandalam Investment & Finance', sector: 'Financial Services', subIndustry: 'Commercial Vehicle & Home Equity', type: 'stock', capTier: 'LARGE', lotSize: 625, isFO: true, aliases: ['murugappa', 'chola', 'cholamandalam'] },
  { symbol: 'MUTHOOTFIN', name: 'Muthoot Finance Ltd', sector: 'Financial Services', subIndustry: 'Secured Gold Jewellery Lending', type: 'stock', capTier: 'LARGE', lotSize: 275, isFO: true, aliases: ['gold loan', 'muthoot', 'gold financing'] },

  // Healthcare & Diagnostics
  { symbol: 'MAXHEALTH', name: 'Max Healthcare Institute Ltd', sector: 'Pharma & Healthcare', subIndustry: 'Super-Specialty Hospital Chain', type: 'stock', capTier: 'LARGE', lotSize: 525, isFO: true, aliases: ['max hospital', 'super specialty', 'max healthcare'] },
  { symbol: 'FORTIS', name: 'Fortis Healthcare Ltd', sector: 'Pharma & Healthcare', subIndustry: 'IHH Healthcare Hospital Network', type: 'stock', capTier: 'MID', lotSize: 775, isFO: true, aliases: ['fortis', 'ihh'] },
  { symbol: 'MEDANTA', name: 'Global Health Ltd (Medanta)', sector: 'Pharma & Healthcare', subIndustry: 'Cardiac & Multi-Organ Transplants', type: 'stock', capTier: 'MID', lotSize: null, isFO: false, aliases: ['medanta', 'dr trehan'] },
  { symbol: 'LUPIN', name: 'Lupin Ltd', sector: 'Pharma & Healthcare', subIndustry: 'Generics & Respiratory', type: 'stock', capTier: 'LARGE', lotSize: 425, isFO: true, aliases: ['lupin', 'respiratory'] },
  { symbol: 'ZYDUSLIFE', name: 'Zydus Lifesciences Ltd', sector: 'Pharma & Healthcare', subIndustry: 'Biosimilars & US Generics', type: 'stock', capTier: 'LARGE', lotSize: 450, isFO: true, aliases: ['zydus', 'cadila'] },
  { symbol: 'TORNTPHARM', name: 'Torrent Pharmaceuticals Ltd', sector: 'Pharma & Healthcare', subIndustry: 'Cardiovascular & CNS Therapies', type: 'stock', capTier: 'LARGE', lotSize: 125, isFO: true, aliases: ['torrent pharma'] },
  { symbol: 'MANKIND', name: 'Mankind Pharma Ltd', sector: 'Pharma & Healthcare', subIndustry: 'Domestic Formulations & Manforce', type: 'stock', capTier: 'LARGE', lotSize: 250, isFO: true, aliases: ['mankind', 'prega news', 'gas-o-fast'] },
  { symbol: 'AUROPHARMA', name: 'Aurobindo Pharma Ltd', sector: 'Pharma & Healthcare', subIndustry: 'Oral Solides & Sterile Injectables', type: 'stock', capTier: 'LARGE', lotSize: 550, isFO: true, aliases: ['aurobindo', 'auro pharma'] },
  { symbol: 'BIOCON', name: 'Biocon Ltd', sector: 'Pharma & Healthcare', subIndustry: 'Insulins & Monoclonal Antibodies', type: 'stock', capTier: 'MID', lotSize: 2500, isFO: true, aliases: ['biocon', 'kiran mazumdar shaw', 'biosimilars'] },

  // Consumer, QSR & Retail
  { symbol: 'VBL', name: 'Varun Beverages Ltd', sector: 'FMCG', subIndustry: 'PepsiCo Bottler & Sting Energy', type: 'stock', capTier: 'LARGE', lotSize: 1275, isFO: true, aliases: ['pepsico', 'sting', 'varun', 'mountain dew'] },
  { symbol: 'DMART', name: 'Avenue Supermarts Ltd (DMart)', sector: 'Consumption', subIndustry: 'Everyday Low Price Groceries', type: 'stock', capTier: 'LARGE', lotSize: 150, isFO: true, aliases: ['dmart', 'radhakishan damani', 'supermarket'] },
  { symbol: 'SWIGGY', name: 'Swiggy Ltd (Instamart)', sector: 'Consumption', subIndustry: 'Q-Commerce & Dineout', type: 'stock', capTier: 'LARGE', lotSize: 1825, isFO: true, aliases: ['swiggy', 'instamart', 'dineout', 'food delivery'] },
  { symbol: 'KALYANKJIL', name: 'Kalyan Jewellers India Ltd', sector: 'Consumption', subIndustry: 'Pan-India Showrooms & Candere', type: 'stock', capTier: 'MID', lotSize: 1350, isFO: true, aliases: ['kalyan', 'candere', 'gold jewellery'] },
  { symbol: 'JUBLFOOD', name: 'Jubilant FoodWorks Ltd', sector: 'Consumption', subIndustry: 'Dominos Pizza & Popeyes', type: 'stock', capTier: 'MID', lotSize: 1250, isFO: true, aliases: ['dominos', 'pizza', 'jubilant', 'dunkin'] },
  { symbol: 'DEVYANI', name: 'Devyani International Ltd', sector: 'Consumption', subIndustry: 'KFC, Pizza Hut & Costa Coffee', type: 'stock', capTier: 'MID', lotSize: null, isFO: false, aliases: ['kfc', 'pizza hut', 'costa coffee', 'devyani'] },
  { symbol: 'DABUR', name: 'Dabur India Ltd', sector: 'FMCG', subIndustry: 'Chyawanprash, Real Juice & Vatika', type: 'stock', capTier: 'LARGE', lotSize: 1250, isFO: true, aliases: ['dabur', 'ayurveda', 'real juice'] },
  { symbol: 'MARICO', name: 'Marico Ltd', sector: 'FMCG', subIndustry: 'Parachute Coconut Oil & Saffola', type: 'stock', capTier: 'LARGE', lotSize: 1200, isFO: true, aliases: ['marico', 'parachute', 'saffola'] },
  { symbol: 'GODREJCP', name: 'Godrej Consumer Products Ltd', sector: 'FMCG', subIndustry: 'Goodknight, HIT & Cinthol', type: 'stock', capTier: 'LARGE', lotSize: 500, isFO: true, aliases: ['godrej consumer', 'goodknight', 'cinthol'] },
  { symbol: 'COLPAL', name: 'Colgate-Palmolive (India) Ltd', sector: 'FMCG', subIndustry: 'Colgate Toothpaste Monopoly', type: 'stock', capTier: 'LARGE', lotSize: 275, isFO: true, aliases: ['colgate', 'toothpaste', 'oral care'] },
  { symbol: 'PAGEIND', name: 'Page Industries Ltd (Jockey)', sector: 'Consumption', subIndustry: 'Jockey & Speedo Licensee', type: 'stock', capTier: 'MID', lotSize: 20, isFO: true, aliases: ['jockey', 'page industries', 'innerwear'] },

  // Mobility, 2W & Auto Ancillaries
  { symbol: 'TATAMOTORS', name: 'Tata Motors Ltd (JLR & Commercial Vehicles)', sector: 'Automobiles', subIndustry: 'Passenger EV, JLR Luxury & Commercial Vehicles', type: 'stock', capTier: 'LARGE', lotSize: 550, isFO: true, aliases: ['tata motors', 'jlr', 'jaguar', 'harrier', 'nexon ev'] },
  { symbol: 'TVSMOTOR', name: 'TVS Motor Company Ltd', sector: 'Automobiles', subIndustry: 'iQube EV, Apache & Norton', type: 'stock', capTier: 'LARGE', lotSize: 175, isFO: true, aliases: ['tvs', 'tvs iqube', 'tvs apache', '2-wheeler'] },
  { symbol: 'ASHOKLEY', name: 'Ashok Leyland Ltd', sector: 'Automobiles', subIndustry: 'Medium & Heavy Trucks, Switch EV', type: 'stock', capTier: 'MID', lotSize: 5000, isFO: true, aliases: ['hinduja', 'trucks', 'switch mobility', 'ashok leyland'] },
  { symbol: 'BHARATFORG', name: 'Bharat Forge Ltd', sector: 'Infrastructure', subIndustry: 'Automotive Forgings & ATAGS Artillery', type: 'stock', capTier: 'LARGE', lotSize: 500, isFO: true, aliases: ['bharat forge', 'kalyani', 'artillery guns', 'forging'] },
  { symbol: 'MOTHERSON', name: 'Samvardhana Motherson International Ltd', sector: 'Automobiles', subIndustry: 'Wiring Harnesses & Vision Systems', type: 'stock', capTier: 'LARGE', lotSize: 6150, isFO: true, aliases: ['motherson sumi', 'wiring harness'] },
  { symbol: 'SONACOMS', name: 'Sona BLW Precision Forgings Ltd', sector: 'Automobiles', subIndustry: 'Differential Gears & Traction Motors', type: 'stock', capTier: 'MID', lotSize: 1225, isFO: true, aliases: ['sona coms', 'ev gears'] },
  { symbol: 'EXIDEIND', name: 'Exide Industries Ltd', sector: 'Automobiles', subIndustry: 'Lead Acid & Lithium Gigafactory', type: 'stock', capTier: 'MID', lotSize: 1200, isFO: true, aliases: ['exide', 'batteries', 'lithium cell', 'hyundai kia tieup'] },
  { symbol: 'MRF', name: 'MRF Ltd', sector: 'Automobiles', subIndustry: 'Tyre Market Leader', type: 'stock', capTier: 'LARGE', lotSize: 5, isFO: true, aliases: ['mrf', 'tyres', 'mrf tyre'] },
  { symbol: 'APOLLOTYRE', name: 'Apollo Tyres Ltd', sector: 'Automobiles', subIndustry: 'Vredestein & Truck Tyres', type: 'stock', capTier: 'MID', lotSize: 1700, isFO: true, aliases: ['apollo tyres', 'vredestein'] },
  { symbol: 'BALKRISIND', name: 'Balkrishna Industries Ltd (BKT)', sector: 'Automobiles', subIndustry: 'Agricultural & Mining Tyres', type: 'stock', capTier: 'MID', lotSize: 200, isFO: true, aliases: ['bkt', 'balkrishna', 'off-highway tyres'] },
  { symbol: 'BOSCHLTD', name: 'Bosch Ltd', sector: 'Automobiles', subIndustry: 'Common Rail & EV Powertrains', type: 'stock', capTier: 'LARGE', lotSize: 25, isFO: true, aliases: ['bosch', 'german engineering'] },

  // Consumer Durables, AC & Cables
  { symbol: 'VOLTAS', name: 'Voltas Ltd', sector: 'Consumption', subIndustry: 'Room Air Conditioners & Beko', type: 'stock', capTier: 'MID', lotSize: 375, isFO: true, aliases: ['voltas', 'tata ac', 'cooling', 'air conditioner'] },
  { symbol: 'HAVELLS', name: 'Havells India Ltd (Lloyd)', sector: 'Consumption', subIndustry: 'Switchgear, Fans, Cables & AC', type: 'stock', capTier: 'LARGE', lotSize: 500, isFO: true, aliases: ['havells', 'lloyd', 'switchgear', 'fans'] },
  { symbol: 'CROMPTON', name: 'Crompton Greaves Consumer Electricals', sector: 'Consumption', subIndustry: 'Fans, Lighting & Butterfly Appliances', type: 'stock', capTier: 'MID', lotSize: 2150, isFO: true, aliases: ['crompton', 'fans', 'appliances'] },

  // Specialty Chemicals & Fertilizers
  { symbol: 'PIIND', name: 'PI Industries Ltd', sector: 'Chemicals', subIndustry: 'Custom Synthesis & Nominee Gold', type: 'stock', capTier: 'LARGE', lotSize: 175, isFO: true, aliases: ['pi ind', 'csm', 'agrochemicals'] },
  { symbol: 'SRF', name: 'SRF Ltd', sector: 'Chemicals', subIndustry: 'Fluorochemicals & Technical Textiles', type: 'stock', capTier: 'LARGE', lotSize: 200, isFO: true, aliases: ['srf', 'fluorochemicals', 'refrigerants'] },
  { symbol: 'NAVINFLUOR', name: 'Navin Fluorine International Ltd', sector: 'Chemicals', subIndustry: 'HPP & CDMO Inhalation', type: 'stock', capTier: 'MID', lotSize: 75, isFO: true, aliases: ['navin fluorine', 'fluorine'] },
  { symbol: 'DEEPAKNTR', name: 'Deepak Nitrite Ltd', sector: 'Chemicals', subIndustry: 'Phenol, Acetone & Nitration', type: 'stock', capTier: 'MID', lotSize: 300, isFO: true, aliases: ['deepak nitrite', 'phenol'] },
  { symbol: 'ATUL', name: 'Atul Ltd', sector: 'Chemicals', subIndustry: 'Aromatics & Epoxy Resins', type: 'stock', capTier: 'MID', lotSize: 75, isFO: true, aliases: ['atul', 'dyes', 'polymers'] },
  { symbol: 'COROMANDEL', name: 'Coromandel International Ltd', sector: 'Chemicals', subIndustry: 'Phosphatic Fertilizers (Murugappa)', type: 'stock', capTier: 'LARGE', lotSize: 300, isFO: true, aliases: ['coromandel', 'fertilizers', 'gromor'] },
  { symbol: 'UPL', name: 'UPL Ltd', sector: 'Chemicals', subIndustry: 'Post-Patent Agrochemicals', type: 'stock', capTier: 'MID', lotSize: 1355, isFO: true, aliases: ['upl', 'agrochemicals'] },
  { symbol: 'TATACHEM', name: 'Tata Chemicals Ltd', sector: 'Chemicals', subIndustry: 'Soda Ash & Sodium Bicarbonate', type: 'stock', capTier: 'MID', lotSize: 550, isFO: true, aliases: ['tata chem', 'soda ash'] },

  // Metals & Mining
  { symbol: 'JINDALSTEL', name: 'Jindal Steel & Power Ltd', sector: 'Metals & Mining', subIndustry: 'Plates, Rails & Pellets', type: 'stock', capTier: 'LARGE', lotSize: 625, isFO: true, aliases: ['jspl', 'jindal steel', 'naveen jindal'] },
  { symbol: 'NMDC', name: 'NMDC Ltd', sector: 'Metals & Mining', subIndustry: 'Iron Ore Merchant Mining', type: 'stock', capTier: 'LARGE', lotSize: 6750, isFO: true, aliases: ['nmdc', 'iron ore', 'bailadila'] },
  { symbol: 'SAIL', name: 'Steel Authority of India Ltd', sector: 'Metals & Mining', subIndustry: 'Bhilai & Bokaro Integrated Plants', type: 'stock', capTier: 'MID', lotSize: 4700, isFO: true, aliases: ['sail', 'steel authority', 'psu steel'] },
  { symbol: 'VEDL', name: 'Vedanta Ltd', sector: 'Metals & Mining', subIndustry: 'Zinc, Aluminium, Oil & Power', type: 'stock', capTier: 'LARGE', lotSize: 1150, isFO: true, aliases: ['vedanta', 'anil agarwal', 'dividend yield'] },
  { symbol: 'NATIONALUM', name: 'National Aluminium Company Ltd', sector: 'Metals & Mining', subIndustry: 'Low-Cost Alumina Smelting', type: 'stock', capTier: 'MID', lotSize: 1875, isFO: true, aliases: ['nalco', 'nationalum', 'aluminium'] },
  { symbol: 'HINDZINC', name: 'Hindustan Zinc Ltd', sector: 'Metals & Mining', subIndustry: 'World Top Zinc & Silver Miner', type: 'stock', capTier: 'LARGE', lotSize: 1225, isFO: true, aliases: ['hindustan zinc', 'silver mining', 'zinc'] },
  { symbol: 'APLAPOLLO', name: 'APL Apollo Tubes Ltd', sector: 'Metals & Mining', subIndustry: 'Hollow Sections & Roofing Tubes', type: 'stock', capTier: 'MID', lotSize: 350, isFO: true, aliases: ['apl apollo', 'steel tubes'] },
  { symbol: 'HINDCOPPER', name: 'Hindustan Copper Ltd', sector: 'Metals & Mining', subIndustry: 'Primary Copper Ore Refining', type: 'stock', capTier: 'MID', lotSize: 2650, isFO: true, aliases: ['hindustan copper', 'copper mining'] },
  { symbol: 'RATNAMANI', name: 'Ratnamani Metals & Tubes Ltd', sector: 'Infrastructure', subIndustry: 'Stainless & Carbon Steel Pipes', type: 'stock', capTier: 'MID', lotSize: null, isFO: false, aliases: ['ratnamani', 'pipes'] },

  // Aviation, Logistics & Media
  { symbol: 'INDIGO', name: 'InterGlobe Aviation Ltd (IndiGo)', sector: 'Infrastructure', subIndustry: 'Low-Cost Carrier Monopoly', type: 'stock', capTier: 'LARGE', lotSize: 150, isFO: true, aliases: ['indigo', 'interglobe', 'airlines', 'aviation'] },
  { symbol: 'CONCOR', name: 'Container Corporation of India Ltd', sector: 'Infrastructure', subIndustry: 'Inland Container Depots (ICD)', type: 'stock', capTier: 'MID', lotSize: 1250, isFO: true, aliases: ['concor', 'container logistics'] },
  { symbol: 'DELHIVERY', name: 'Delhivery Ltd', sector: 'Infrastructure', subIndustry: 'Automated Sortation Hubs', type: 'stock', capTier: 'MID', lotSize: 2075, isFO: true, aliases: ['delhivery', 'courier', 'logistics'] },
  { symbol: 'PVRINOX', name: 'PVR INOX Ltd', sector: 'Media', subIndustry: 'Cinema Screens & F&B', type: 'stock', capTier: 'MID', lotSize: 400, isFO: true, aliases: ['pvr', 'inox', 'multiplex', 'movies'] },
  { symbol: 'SUNTV', name: 'Sun TV Network Ltd', sector: 'Media', subIndustry: 'South Indian Regional Channels & IPL', type: 'stock', capTier: 'MID', lotSize: 1500, isFO: true, aliases: ['sun tv', 'maran', 'sunrisers'] },
  { symbol: 'ZEEL', name: 'Zee Entertainment Enterprises Ltd', sector: 'Media', subIndustry: 'Zee5 & Satellite Broadcasting', type: 'stock', capTier: 'MID', lotSize: 3000, isFO: true, aliases: ['zee', 'zeel', 'zee5'] },

  // ─────────────────────────────────────────────────────────────
  // 4. LEADING INDIAN ETFS (EXCHANGE TRADED FUNDS)
  // ─────────────────────────────────────────────────────────────
  { symbol: 'NIFTYBEES', name: 'Nippon India ETF Nifty 50 BeES', sector: 'ETF', subIndustry: 'Nifty 50 Index ETF', type: 'etf', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['nifty bees', 'niftybees', 'nifty etf', 'index fund'] },
  { symbol: 'BANKBEES', name: 'Nippon India ETF Bank BeES', sector: 'ETF', subIndustry: 'Bank Nifty Index ETF', type: 'etf', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['bank bees', 'bankbees', 'bank etf'] },
  { symbol: 'GOLDBEES', name: 'Nippon India ETF Gold BeES', sector: 'ETF', subIndustry: 'Physical Gold Backed ETF', type: 'etf', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['gold bees', 'goldbees', 'gold etf', 'physical gold', 'sona'] },
  { symbol: 'SILVERBEES', name: 'Nippon India ETF Silver BeES', sector: 'ETF', subIndustry: 'Physical Silver Backed ETF', type: 'etf', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['silver bees', 'silverbees', 'silver etf', 'chandi'] },
  { symbol: 'ITBEES', name: 'Nippon India ETF Nifty IT', sector: 'ETF', subIndustry: 'Nifty IT Sector ETF', type: 'etf', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['it bees', 'itbees', 'tech etf'] },
  { symbol: 'AUTOBEES', name: 'Nippon India ETF Nifty Auto', sector: 'ETF', subIndustry: 'Nifty Auto Sector ETF', type: 'etf', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['auto bees', 'autobees', 'auto etf'] },
  { symbol: 'PHARMABEES', name: 'Nippon India ETF Nifty Pharma', sector: 'ETF', subIndustry: 'Pharma Sector ETF', type: 'etf', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['pharma bees', 'pharmabees', 'pharma etf'] },
  { symbol: 'JUNIORBEES', name: 'Nippon India ETF Junior BeES', sector: 'ETF', subIndustry: 'Nifty Next 50 ETF', type: 'etf', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['junior bees', 'juniorbees', 'next 50 etf'] },
  { symbol: 'MID150BEES', name: 'Nippon India ETF Nifty Midcap 150', sector: 'ETF', subIndustry: 'Midcap 150 Index ETF', type: 'etf', capTier: 'MID', lotSize: null, isFO: false, aliases: ['midcap bees', 'mid150bees', 'midcap etf'] },
  { symbol: 'CPSEETF', name: 'CPSE ETF (PSU Maharatna & Navratna)', sector: 'ETF', subIndustry: 'Central Public Sector Enterprises', type: 'etf', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['cpse', 'cpse etf', 'psu etf'] },
  { symbol: 'BHARAT22', name: 'ICICI Prudential Bharat 22 ETF', sector: 'ETF', subIndustry: 'Government Disinvestment Index', type: 'etf', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['bharat 22', 'bharat22', 'disinvestment etf'] },
  { symbol: 'MON100', name: 'Motilal Oswal Nasdaq 100 ETF', sector: 'ETF', subIndustry: 'US Tech & Nasdaq 100 in INR', type: 'etf', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['nasdaq', 'nasdaq etf', 'mon100', 'us tech', 'apple', 'nvidia'] },
  { symbol: 'MAFANG', name: 'Mirae Asset NYSE FANG+ ETF', sector: 'ETF', subIndustry: 'US Mega-Cap Tech (Meta, Apple, Google, Nvidia)', type: 'etf', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['fang', 'fang etf', 'mafang', 'magnificent seven'] },
  { symbol: 'LIQUIDBEES', name: 'Nippon India ETF Liquid BeES', sector: 'ETF', subIndustry: 'Daily Dividend Cash Yield ETF', type: 'etf', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['liquid bees', 'liquidbees', 'cash park', 'margin collateral'] },
  { symbol: 'HDFCGOLD', name: 'HDFC Gold ETF', sector: 'ETF', subIndustry: 'Gold Bullion ETF', type: 'etf', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['hdfc gold', 'gold etf'] },
  { symbol: 'SETFNIF50', name: 'SBI Nifty 50 ETF (EPFO Investment)', sector: 'ETF', subIndustry: 'Nifty 50 Index Tracker', type: 'etf', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['sbi nifty etf', 'setfnif50'] },

  // ─────────────────────────────────────────────────────────────
  // 5. MCX COMMODITIES DERIVATIVES
  // ─────────────────────────────────────────────────────────────
  { symbol: 'GOLD', name: 'MCX Gold Futures (1kg / 10g Base)', sector: 'Commodities', subIndustry: 'Precious Metals', type: 'commodity', exchange: 'MCX', capTier: 'LARGE', lotSize: 100, isFO: true, aliases: ['gold', 'mcx gold', 'sona', 'bullion', 'yellow metal'] },
  { symbol: 'GOLDM', name: 'MCX Gold Mini Futures (100g)', sector: 'Commodities', subIndustry: 'Precious Metals Mini', type: 'commodity', exchange: 'MCX', capTier: 'LARGE', lotSize: 10, isFO: true, aliases: ['gold mini', 'goldm', 'mini gold'] },
  { symbol: 'GOLDPETAL', name: 'MCX Gold Petal (1g Contract)', sector: 'Commodities', subIndustry: 'Micro Gold', type: 'commodity', exchange: 'MCX', capTier: 'SMALL', lotSize: 1, isFO: true, aliases: ['gold petal', '1g gold'] },
  { symbol: 'SILVER', name: 'MCX Silver Futures (30kg Contract)', sector: 'Commodities', subIndustry: 'Industrial & Precious Metals', type: 'commodity', exchange: 'MCX', capTier: 'LARGE', lotSize: 30, isFO: true, aliases: ['silver', 'mcx silver', 'chandi', 'white metal'] },
  { symbol: 'SILVERM', name: 'MCX Silver Mini Futures (5kg)', sector: 'Commodities', subIndustry: 'Silver Mini', type: 'commodity', exchange: 'MCX', capTier: 'LARGE', lotSize: 5, isFO: true, aliases: ['silver mini', 'silverm'] },
  { symbol: 'SILVERMIC', name: 'MCX Silver Micro Futures (1kg)', sector: 'Commodities', subIndustry: 'Silver Micro', type: 'commodity', exchange: 'MCX', capTier: 'SMALL', lotSize: 1, isFO: true, aliases: ['silver micro', 'silvermic'] },
  { symbol: 'CRUDEOIL', name: 'MCX WTI/Brent Crude Oil Futures (100 bbl)', sector: 'Commodities', subIndustry: 'Energy & Petroleum', type: 'commodity', exchange: 'MCX', capTier: 'LARGE', lotSize: 100, isFO: true, aliases: ['crude', 'crude oil', 'mcx crude', 'petroleum', 'wti', 'brent'] },
  { symbol: 'CRUDEOILM', name: 'MCX Crude Oil Mini Futures (10 bbl)', sector: 'Commodities', subIndustry: 'Energy Mini', type: 'commodity', exchange: 'MCX', capTier: 'LARGE', lotSize: 10, isFO: true, aliases: ['crude mini', 'crudeoilm'] },
  { symbol: 'NATURALGAS', name: 'MCX Natural Gas Futures (1250 mmBtu)', sector: 'Commodities', subIndustry: 'Energy & Heating Gas', type: 'commodity', exchange: 'MCX', capTier: 'LARGE', lotSize: 1250, isFO: true, aliases: ['nat gas', 'natural gas', 'mcx gas', 'henry hub'] },
  { symbol: 'NATGASMINI', name: 'MCX Natural Gas Mini (250 mmBtu)', sector: 'Commodities', subIndustry: 'Natural Gas Mini', type: 'commodity', exchange: 'MCX', capTier: 'MID', lotSize: 250, isFO: true, aliases: ['nat gas mini', 'natgasmini'] },
  { symbol: 'COPPER', name: 'MCX Copper High Grade Futures (2500 kg)', sector: 'Commodities', subIndustry: 'Base Metals & Electrification', type: 'commodity', exchange: 'MCX', capTier: 'LARGE', lotSize: 2500, isFO: true, aliases: ['copper', 'mcx copper', 'tamba', 'red metal'] },
  { symbol: 'ZINC', name: 'MCX Zinc Futures (5000 kg)', sector: 'Commodities', subIndustry: 'Base Metals Galvanization', type: 'commodity', exchange: 'MCX', capTier: 'LARGE', lotSize: 5000, isFO: true, aliases: ['zinc', 'mcx zinc', 'jasta'] },
  { symbol: 'ALUMINIUM', name: 'MCX Aluminium Futures (5000 kg)', sector: 'Commodities', subIndustry: 'Lightweight Base Metals', type: 'commodity', exchange: 'MCX', capTier: 'LARGE', lotSize: 5000, isFO: true, aliases: ['aluminium', 'mcx aluminium', 'aluminum'] },
  { symbol: 'LEAD', name: 'MCX Lead Futures (5000 kg)', sector: 'Commodities', subIndustry: 'Battery Heavy Metals', type: 'commodity', exchange: 'MCX', capTier: 'LARGE', lotSize: 5000, isFO: true, aliases: ['lead', 'mcx lead', 'seesa'] },
  { symbol: 'COTTON', name: 'MCX Cotton Candy (25 Bales)', sector: 'Commodities', subIndustry: 'Agri Commodity', type: 'commodity', exchange: 'MCX', capTier: 'MID', lotSize: 25, isFO: true, aliases: ['cotton', 'mcx cotton', 'kapas'] },

  // ─────────────────────────────────────────────────────────────
  // 6. CURRENCY DERIVATIVES (CDS)
  // ─────────────────────────────────────────────────────────────
  { symbol: 'USDINR', name: 'US Dollar / Indian Rupee (USD/INR)', sector: 'Forex & Currencies', subIndustry: 'Major Currency Pair', type: 'currency', exchange: 'CDS', capTier: 'LARGE', lotSize: 1000, isFO: true, aliases: ['usdinr', 'dollar', 'usd', 'forex', 'rupee dollar'] },
  { symbol: 'EURINR', name: 'Euro / Indian Rupee (EUR/INR)', sector: 'Forex & Currencies', subIndustry: 'European Currency Pair', type: 'currency', exchange: 'CDS', capTier: 'LARGE', lotSize: 1000, isFO: true, aliases: ['eurinr', 'euro', 'eur'] },
  { symbol: 'GBPINR', name: 'British Pound / Indian Rupee (GBP/INR)', sector: 'Forex & Currencies', subIndustry: 'Sterling Currency Pair', type: 'currency', exchange: 'CDS', capTier: 'LARGE', lotSize: 1000, isFO: true, aliases: ['gbpinr', 'pound', 'gbp', 'sterling'] },
  { symbol: 'JPYINR', name: 'Japanese Yen / 100 Indian Rupee (JPY/INR)', sector: 'Forex & Currencies', subIndustry: 'Asian FX Pair', type: 'currency', exchange: 'CDS', capTier: 'LARGE', lotSize: 1000, isFO: true, aliases: ['jpyinr', 'yen', 'jpy'] },

  // Complete Liquid NSE F&O Universe Additions
  { symbol: '360ONE', name: '360 ONE WAM Ltd (IIFL Wealth)', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'LARGE', lotSize: 500, isFO: true, aliases: ['360one'] },
  { symbol: 'ABCAPITAL', name: 'Aditya Birla Capital Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'MID', lotSize: 1550, isFO: true, aliases: ['abcapital'] },
  { symbol: 'ACUTAAS', name: 'Acutaas Chemicals Ltd', sector: 'Chemicals', subIndustry: 'Specialty Chemicals & Pharma Intermediates', type: 'stock', capTier: 'MID', lotSize: 150, isFO: true, aliases: ['acutaas', 'ami organics'] },
  { symbol: 'ADANIENSOL', name: 'Adani Energy Solutions Ltd', sector: 'Energy, Oil & Gas', subIndustry: 'Energy, Power & Green Transition', type: 'stock', capTier: 'LARGE', lotSize: 675, isFO: true, aliases: ['adaniensol'] },
  { symbol: 'ALKEM', name: 'Alkem Laboratories Ltd', sector: 'Pharma & Healthcare', subIndustry: 'Pharma & Healthcare', type: 'stock', capTier: 'LARGE', lotSize: 125, isFO: true, aliases: ['alkem'] },
  { symbol: 'AMBER', name: 'Amber Enterprises India Ltd', sector: 'FMCG', subIndustry: 'FMCG, Retail & Consumption', type: 'stock', capTier: 'LARGE', lotSize: 100, isFO: true, aliases: ['amber'] },
  { symbol: 'AMBUJACEM', name: 'Ambuja Cements Ltd (Adani)', sector: 'Infrastructure', subIndustry: 'Infrastructure & Capital Goods', type: 'stock', capTier: 'MID', lotSize: 1200, isFO: true, aliases: ['ambujacem'] },
  { symbol: 'ANANDRATHI', name: 'Anand Rathi Wealth Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'MID', lotSize: 250, isFO: true, aliases: ['anandrathi', 'anand rathi', 'wealth'] },
  { symbol: 'APARINDS', name: 'Apar Industries Ltd', sector: 'Infrastructure', subIndustry: 'Conductors, Transformer Oils & Cables', type: 'stock', capTier: 'MID', lotSize: 50, isFO: true, aliases: ['apar', 'aparinds', 'conductors'] },
  { symbol: 'ASTRAL', name: 'Astral Ltd', sector: 'Infrastructure', subIndustry: 'Infrastructure & Capital Goods', type: 'stock', capTier: 'LARGE', lotSize: 425, isFO: true, aliases: ['astral'] },
  { symbol: 'BAJAJHLDNG', name: 'Bajaj Holdings & Investment Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'LARGE', lotSize: null, isFO: false, aliases: ['bajajhldng'] },
  { symbol: 'BANDHANBNK', name: 'Bandhan Bank Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'MID', lotSize: 3600, isFO: true, aliases: ['bandhanbnk'] },
  { symbol: 'BANKINDIA', name: 'Bank of India', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'MID', lotSize: 5200, isFO: true, aliases: ['bankindia'] },
  { symbol: 'BLUESTARCO', name: 'Blue Star Ltd', sector: 'FMCG', subIndustry: 'FMCG, Retail & Consumption', type: 'stock', capTier: 'LARGE', lotSize: 325, isFO: true, aliases: ['bluestarco'] },
  { symbol: 'CAMS', name: 'Computer Age Management Services Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'LARGE', lotSize: 825, isFO: true, aliases: ['cams'] },
  { symbol: 'CUB', name: 'City Union Bank Ltd', sector: 'Banking', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'MID', lotSize: 2325, isFO: true, aliases: ['cub', 'city union bank'] },
  { symbol: 'CUMMINSIND', name: 'Cummins India Ltd', sector: 'Infrastructure', subIndustry: 'Infrastructure & Capital Goods', type: 'stock', capTier: 'LARGE', lotSize: 100, isFO: true, aliases: ['cumminsind'] },
  { symbol: 'ENRIN', name: 'Siemens Energy India Ltd', sector: 'Infrastructure', subIndustry: 'Infrastructure & Capital Goods', type: 'stock', capTier: 'LARGE', lotSize: 175, isFO: true, aliases: ['enrin', 'siemens energy', 'energy'] },
  { symbol: 'FORCEMOT', name: 'Force Motors Ltd', sector: 'Automobiles', subIndustry: 'Automobiles & Mobility', type: 'stock', capTier: 'LARGE', lotSize: 25, isFO: true, aliases: ['forcemot'] },
  { symbol: 'GAIL', name: 'GAIL (India) Ltd', sector: 'Energy, Oil & Gas', subIndustry: 'Energy, Power & Green Transition', type: 'stock', capTier: 'MID', lotSize: 3550, isFO: true, aliases: ['gail'] },
  { symbol: 'GLENMARK', name: 'Glenmark Pharmaceuticals Ltd', sector: 'Pharma & Healthcare', subIndustry: 'Pharma & Healthcare', type: 'stock', capTier: 'LARGE', lotSize: 375, isFO: true, aliases: ['glenmark'] },
  { symbol: 'GMRAIRPORT', name: 'GMR Airports Infrastructure Ltd', sector: 'Infrastructure', subIndustry: 'Infrastructure & Capital Goods', type: 'stock', capTier: 'MID', lotSize: 6975, isFO: true, aliases: ['gmrairport'] },
  { symbol: 'GODFRYPHLP', name: 'Godfrey Phillips India Ltd', sector: 'FMCG', subIndustry: 'FMCG, Retail & Consumption', type: 'stock', capTier: 'LARGE', lotSize: 275, isFO: true, aliases: ['godfryphlp'] },
  { symbol: 'GVT&D', name: 'GE Vernova T&D India Ltd', sector: 'Infrastructure', subIndustry: 'Infrastructure & Capital Goods', type: 'stock', capTier: 'LARGE', lotSize: 125, isFO: true, aliases: ['gvt&d'] },
  { symbol: 'HDFCLIFE', name: 'HDFC Life Insurance Company Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'MID', lotSize: 1100, isFO: true, aliases: ['hdfclife'] },
  { symbol: 'HINDPETRO', name: 'Hindustan Petroleum Corporation Ltd', sector: 'Energy, Oil & Gas', subIndustry: 'Energy, Power & Green Transition', type: 'stock', capTier: 'MID', lotSize: 2025, isFO: true, aliases: ['hindpetro'] },
  { symbol: 'ICICIGI', name: 'ICICI Lombard General Insurance Co Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'LARGE', lotSize: 325, isFO: true, aliases: ['icicigi'] },
  { symbol: 'ICICILIFE', name: 'ICICI Prudential Life Insurance Co Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'LARGE', lotSize: 925, isFO: true, aliases: ['icicilife', 'icicipruli'] },
  { symbol: 'ICICIPRULI', name: 'ICICI Prudential Life Insurance Co Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'LARGE', lotSize: 925, isFO: true, aliases: ['icicipruli'] },
  { symbol: 'IDEA', name: 'Vodafone Idea Ltd', sector: 'Telecom & Media', subIndustry: 'Telecom, Ports & Logistics', type: 'stock', capTier: 'MID', lotSize: 71475, isFO: true, aliases: ['idea'] },
  { symbol: 'IEX', name: 'Indian Energy Exchange Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'MID', lotSize: null, isFO: false, aliases: ['iex'] },
  { symbol: 'INDHOTEL', name: 'The Indian Hotels Company Ltd (Taj)', sector: 'FMCG', subIndustry: 'FMCG, Retail & Consumption', type: 'stock', capTier: 'MID', lotSize: 1000, isFO: true, aliases: ['indhotel'] },
  { symbol: 'INDIANB', name: 'Indian Bank', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'MID', lotSize: 1000, isFO: true, aliases: ['indianb'] },
  { symbol: 'INDUSTOWER', name: 'Indus Towers Ltd', sector: 'Telecom & Media', subIndustry: 'Telecom, Ports & Logistics', type: 'stock', capTier: 'MID', lotSize: 1700, isFO: true, aliases: ['industower'] },
  { symbol: 'IOC', name: 'Indian Oil Corporation Ltd', sector: 'Energy, Oil & Gas', subIndustry: 'Energy, Power & Green Transition', type: 'stock', capTier: 'MID', lotSize: 4875, isFO: true, aliases: ['ioc'] },
  { symbol: 'JSWENERGY', name: 'JSW Energy Ltd', sector: 'Energy, Oil & Gas', subIndustry: 'Energy, Power & Green Transition', type: 'stock', capTier: 'MID', lotSize: 1075, isFO: true, aliases: ['jswenergy'] },
  { symbol: 'KARURVYSYA', name: 'Karur Vysya Bank Ltd', sector: 'Banking', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'MID', lotSize: 1550, isFO: true, aliases: ['karurvysya', 'kvb', 'karur vysya'] },
  { symbol: 'LAURUSLABS', name: 'Laurus Labs Ltd', sector: 'Pharma & Healthcare', subIndustry: 'Pharma & Healthcare', type: 'stock', capTier: 'LARGE', lotSize: 425, isFO: true, aliases: ['lauruslabs'] },
  { symbol: 'LICHSGFIN', name: 'LIC Housing Finance Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'MID', lotSize: 1000, isFO: true, aliases: ['lichsgfin'] },
  { symbol: 'LICI', name: 'Life Insurance Corporation of India', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'MID', lotSize: 1400, isFO: true, aliases: ['lici'] },
  { symbol: 'LTF', name: 'L&T Finance Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'MID', lotSize: 2250, isFO: true, aliases: ['ltf'] },
  { symbol: 'LTM', name: 'LTIMindtree Ltd', sector: 'Technology & IT', subIndustry: 'IT, Software & Technology', type: 'stock', capTier: 'LARGE', lotSize: 150, isFO: true, aliases: ['ltm'] },
  { symbol: 'MAHABANK', name: 'Bank of Maharashtra', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'MID', lotSize: 6500, isFO: true, aliases: ['mahabank'] },
  { symbol: 'MANAPPURAM', name: 'Manappuram Finance Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'MID', lotSize: 3000, isFO: true, aliases: ['manappuram'] },
  { symbol: 'MFSL', name: 'Max Financial Services Ltd (Max Life)', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'LARGE', lotSize: 400, isFO: true, aliases: ['mfsl'] },
  { symbol: 'MOTILALOFS', name: 'Motilal Oswal Financial Services Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'LARGE', lotSize: 775, isFO: true, aliases: ['motilalofs'] },
  { symbol: 'NAM-INDIA', name: 'Nippon Life India Asset Management Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'LARGE', lotSize: 625, isFO: true, aliases: ['nam-india'] },
  { symbol: 'NAUKRI', name: 'Info Edge (India) Ltd (Naukri/Zomato)', sector: 'Technology & IT', subIndustry: 'IT, Software & Technology', type: 'stock', capTier: 'LARGE', lotSize: 550, isFO: true, aliases: ['naukri'] },
  { symbol: 'NBCC', name: 'NBCC (India) Ltd', sector: 'Infrastructure', subIndustry: 'Infrastructure & Capital Goods', type: 'stock', capTier: 'MID', lotSize: 6500, isFO: true, aliases: ['nbcc'] },
  { symbol: 'NYKAA', name: 'FSN E-Commerce Ventures Ltd (Nykaa)', sector: 'FMCG', subIndustry: 'FMCG, Retail & Consumption', type: 'stock', capTier: 'MID', lotSize: 3125, isFO: true, aliases: ['nykaa'] },
  { symbol: 'OIL', name: 'Oil India Ltd', sector: 'Energy, Oil & Gas', subIndustry: 'Energy, Power & Green Transition', type: 'stock', capTier: 'MID', lotSize: 1400, isFO: true, aliases: ['oil'] },
  { symbol: 'PATANJALI', name: 'Patanjali Foods Ltd', sector: 'FMCG', subIndustry: 'FMCG, Retail & Consumption', type: 'stock', capTier: 'MID', lotSize: 1075, isFO: true, aliases: ['patanjali'] },
  { symbol: 'PAYTM', name: 'One97 Communications Ltd (Paytm)', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'LARGE', lotSize: 725, isFO: true, aliases: ['paytm'] },
  { symbol: 'PETRONET', name: 'Petronet LNG Ltd', sector: 'Energy, Oil & Gas', subIndustry: 'Energy, Power & Green Transition', type: 'stock', capTier: 'MID', lotSize: 1900, isFO: true, aliases: ['petronet'] },
  { symbol: 'PIDILITIND', name: 'Pidilite Industries Ltd (Fevicol)', sector: 'Chemicals', subIndustry: 'Specialty Chemicals & Agriculture', type: 'stock', capTier: 'LARGE', lotSize: 500, isFO: true, aliases: ['pidilitind'] },
  { symbol: 'PNBHOUSING', name: 'PNB Housing Finance Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'LARGE', lotSize: 650, isFO: true, aliases: ['pnbhousing'] },
  { symbol: 'POLICYBZR', name: 'PB Fintech Ltd (Policybazaar)', sector: 'Technology & IT', subIndustry: 'IT, Software & Technology', type: 'stock', capTier: 'LARGE', lotSize: 350, isFO: true, aliases: ['policybzr'] },
  { symbol: 'POWERINDIA', name: 'Hitachi Energy India Ltd', sector: 'Infrastructure', subIndustry: 'Infrastructure & Capital Goods', type: 'stock', capTier: 'LARGE', lotSize: 25, isFO: true, aliases: ['powerindia'] },
  { symbol: 'RADICO', name: 'Radico Khaitan Ltd (Magic Moments)', sector: 'FMCG', subIndustry: 'FMCG, Retail & Consumption', type: 'stock', capTier: 'LARGE', lotSize: 150, isFO: true, aliases: ['radico'] },
  { symbol: 'RBLBANK', name: 'RBL Bank Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'MID', lotSize: 3175, isFO: true, aliases: ['rblbank'] },
  { symbol: 'SBICARD', name: 'SBI Cards and Payment Services Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'LARGE', lotSize: 800, isFO: true, aliases: ['sbicard'] },
  { symbol: 'SBILIFE', name: 'SBI Life Insurance Company Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'LARGE', lotSize: 375, isFO: true, aliases: ['sbilife'] },
  { symbol: 'SHREECEM', name: 'Shree Cement Ltd', sector: 'Infrastructure', subIndustry: 'Infrastructure & Capital Goods', type: 'stock', capTier: 'LARGE', lotSize: 25, isFO: true, aliases: ['shreecem'] },
  { symbol: 'SUPREMEIND', name: 'Supreme Industries Ltd', sector: 'Infrastructure', subIndustry: 'Infrastructure & Capital Goods', type: 'stock', capTier: 'LARGE', lotSize: 175, isFO: true, aliases: ['supremeind'] },
  { symbol: 'SYRMA', name: 'Syrma SGS Technology Ltd', sector: 'IT & Software', subIndustry: 'EMS, Electronics & Semiconductor Manufacturing', type: 'stock', capTier: 'MID', lotSize: 325, isFO: true, aliases: ['syrma', 'syrma sgs', 'ems'] },
  { symbol: 'TIINDIA', name: 'Tube Investments of India Ltd', sector: 'Automobiles', subIndustry: 'Automobiles & Mobility', type: 'stock', capTier: 'LARGE', lotSize: 200, isFO: true, aliases: ['tiindia'] },
  { symbol: 'UNITDSPR', name: 'United Spirits Ltd (Diageo McDowell)', sector: 'FMCG', subIndustry: 'FMCG, Retail & Consumption', type: 'stock', capTier: 'LARGE', lotSize: 400, isFO: true, aliases: ['unitdspr'] },
  { symbol: 'UNOMINDA', name: 'Uno Minda Ltd', sector: 'Automobiles', subIndustry: 'Automobiles & Mobility', type: 'stock', capTier: 'LARGE', lotSize: 550, isFO: true, aliases: ['unominda'] },
  { symbol: 'UJJIVANSFB', name: 'Ujjivan Small Finance Bank Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'MID', lotSize: 8000, isFO: true, aliases: ['ujjivansfb', 'ujjivan', 'ujjivan bank'] },
  { symbol: 'VMM', name: 'V-Guard Industries Ltd', sector: 'FMCG', subIndustry: 'FMCG, Retail & Consumption', type: 'stock', capTier: 'MID', lotSize: 4850, isFO: true, aliases: ['vmm'] },
  { symbol: 'YESBANK', name: 'Yes Bank Ltd', sector: 'Financials', subIndustry: 'Banking & Financial Services', type: 'stock', capTier: 'MID', lotSize: 31100, isFO: true, aliases: ['yesbank'] },
]

export const COUNCIL_REGISTRY = [
  { id: 'breakout', name: 'Breakout Momentum Council', icon: '🚀', members: ['minervini', 'wyckoff', 'oneil', 'forensic'], desc: 'SEPA VCP setups, CAN SLIM volume confirmation, and forensic quality audit.' },
  { id: 'options_sniper', name: 'Options Sniper Council', icon: '🎯', members: ['smc', 'taleb', 'simons'], desc: 'ICT order block sweeps, defined-risk asymmetry, and statistical arbitrage.' },
  { id: 'multibagger', name: 'Multibagger Compounder Council', icon: '💎', members: ['kedia', 'buffett', 'munger', 'jhunjhunwala', 'forensic'], desc: 'SMILE framework, durable business moats, and forensic integrity.' },
  { id: 'macro_regime', name: 'Macro & Flow Regime Council', icon: '🌐', members: ['soros', 'jhunjhunwala', 'simons', 'forensic'], desc: 'Global liquidity, FII/DII institutional positioning, and cross-asset reflexivity.' },
  { id: 'core_value', name: 'Core Value & Quality Council', icon: '🏛️', members: ['buffett', 'munger', 'lynch', 'forensic'], desc: 'High ROE, conservative debt, earnings consistency, and margin of safety.' },
]

export const PERSONA_REGISTRY = [
  { id: 'minervini', name: 'Mark Minervini', icon: '🚀', style: 'SEPA / VCP Breakout Specialist', desc: '8-point Trend Template, Volatility Contraction, and strict loss cutting.' },
  { id: 'kedia', name: 'Vijay Kedia', icon: '💎', style: 'SMILE Multibagger Framework', desc: 'Small size, Market potential, Investment in management, Large earnings growth.' },
  { id: 'jhunjhunwala', name: 'Rakesh Jhunjhunwala', icon: '🐂', style: 'Indian Growth & Moats', desc: 'Demographic tailwinds, structural consumption growth, and conviction holding.' },
  { id: 'buffett', name: 'Warren Buffett', icon: '🏛️', style: 'Deep Value & Moat Quality', desc: 'Durable competitive advantages, high ROE, owner earnings, and margin of safety.' },
  { id: 'munger', name: 'Charlie Munger', icon: '🧠', style: 'Quality Compounders & Inversion', desc: 'Moat preservation, mental models, and avoiding institutional stupidity.' },
  { id: 'lynch', name: 'Peter Lynch', icon: '🛍️', style: 'GARP & Fast Growers', desc: 'PEG ratio, fast growing smallcaps, and bottom-up consumer insights.' },
  { id: 'taleb', name: 'Nassim Taleb', icon: '🛡️', style: 'Defined-Risk Convexity & Tail Risk', desc: 'Antifragility, strictly capped downside, and unhedged explosive upside.' },
  { id: 'soros', name: 'George Soros', icon: '🌐', style: 'Macro Reflexivity & Flows', desc: 'Macro regime shifts, feedback loops, and asymmetric trend capitalizing.' },
  { id: 'wyckoff', name: 'Richard Wyckoff', icon: '📈', style: 'VSA & Accumulation Springs', desc: 'Volume Spread Analysis, smart money accumulation, and effort vs result.' },
  { id: 'oneil', name: 'William O’Neil', icon: '📊', style: 'CAN SLIM Momentum', desc: 'Quarterly EPS acceleration, institutional sponsorship, and base breakouts.' },
  { id: 'smc', name: 'Smart Money (SMC / ICT)', icon: '🎯', style: 'Order Blocks & Liquidity', desc: 'Fractal CHoCH, unmitigated Demand/Supply blocks, and Fair Value Gaps.' },
  { id: 'simons', name: 'Jim Simons (Renaissance)', icon: '🔢', style: 'Statistical Arbitrage & Quant', desc: 'Mean reversion, volatility dispersion, and quantitative edges.' },
  { id: 'forensic', name: 'Forensic Auditor', icon: '🔍', style: 'Governance & Forensic Audit', desc: 'Beneish M-Score manipulation detection, Altman Z-Score, and promoter pledging.' },
]

export const QUANT_COMMANDS = [
  { cmd: 'analyze', label: 'AI Multi-Agent Synthesis', icon: '⚡', usage: 'analyze [SYMBOL]', desc: 'Full parallel bull/bear research & deep reasoning synthesis' },
  { cmd: 'brief', label: 'Morning Market Brief', icon: '🌅', usage: 'brief', desc: 'Macro posture, India VIX, NIFTY breadth & morning setups' },
  { cmd: 'radar', label: 'Top 10 High-Conviction Radar', icon: '🎯', usage: 'radar', desc: 'Algorithmic ranking across 500+ NSE liquid assets' },
  { cmd: 'structure', label: 'Market Structure & SMC', icon: '🏛️', usage: 'structure [SYMBOL]', desc: 'Order blocks, CHoCH reversals, VAH/VAL volume profile' },
  { cmd: 'multibagger', label: 'Minervini Stage 2 & VCP', icon: '💎', usage: 'multibagger [SYMBOL]', desc: '8-point Trend Template, VCP contractions, Stage 2 Markup' },
  { cmd: 'spreads', label: 'Defined-Risk Spread Builder', icon: '🛡️', usage: 'spreads [SYMBOL] [TYPE]', desc: 'Bull Call, Bear Put, Iron Condor with Max Gain & Loss' },
  { cmd: 'forensic', label: 'Forensic Accounting Audit', icon: '🔍', usage: 'forensic [SYMBOL]', desc: 'Beneish M-Score, Altman Z-Score & share pledging risk' },
  { cmd: 'whales', label: 'Marquee Whale & SAST Tracker', icon: '🐋', usage: 'whales', desc: 'Bulk/Block deals from Kacholia, Agrawal, Rare Enterprises' },
  { cmd: 'accuracy', label: 'Persona Accuracy Scoreboard', icon: '🏆', usage: 'accuracy', desc: 'Empirical win-rate matrix & dynamic calibrated weights' },
  { cmd: 'bigmove', label: 'Big Move Predictor', icon: '🚀', usage: 'bigmove [SYMBOL]', desc: 'Directional squeeze probability & imminent expansion' },
  { cmd: 'rrg', label: 'Sector Relative Rotation Graph', icon: '🌐', usage: 'rrg', desc: 'JdK RS-Ratio vs RS-Momentum sector momentum matrix' },
  { cmd: 'flows', label: 'FII / DII Institutional Flows', icon: '🌊', usage: 'flows', desc: 'Daily & 5-day cumulative institutional flows' },
  { cmd: 'funnel', label: 'Smart Funnel 4-Stage Screen', icon: '🎯', usage: 'funnel nifty_50', desc: 'Zero-token deterministic filter before LLM debate' },
  { cmd: 'lifecycle', label: 'Position Lifecycle & Trailing SL', icon: '📡', usage: 'lifecycle [SYM] [ENTRY] [SL]', desc: 'Active trade 2R breakeven & Chandelier ATR trailing stop' },
  { cmd: 'size', label: 'Volatility Risk-Parity Sizer', icon: '⚖️', usage: 'size [SYM] [ENTRY] [SL]', desc: 'Position sizing with F&O contract quantization' },
  { cmd: 'oi', label: 'Options Open Interest Profile', icon: '📊', usage: 'oi [SYMBOL]', desc: 'Call/Put build-up, PCR & Max Pain analysis' },
  { cmd: 'payoff', label: 'Option Strategy Payoff Curve', icon: '📈', usage: 'payoff [SYMBOL]', desc: 'Multi-leg Greeks and Breakeven payoff simulation' },
  { cmd: 'tax', label: 'Capital Gains Tax Estimator', icon: '🧾', usage: 'tax [GAIN] [DAYS]', desc: 'Indian STCG 20%, LTCG 12.5% and STT calculations' },
  { cmd: 'harvest', label: 'Tax-Loss Harvesting Scanner', icon: '🌾', usage: 'harvest', desc: 'Scan underwater holdings to offset taxable capital gains' },
  { cmd: 'scan', label: 'Live Market Momentum Heatmap', icon: '🔍', usage: 'scan', desc: 'Real-time NSE F&O gainers, losers and volume breakouts' },
]

// ── RECENT SEARCHES LOCALSTORAGE STORAGE ───────────────────────
const RECENT_KEY = 'chanakya_recent_searches_v1'

export function getRecentSearches() {
  try {
    const raw = typeof window !== 'undefined' ? window.localStorage?.getItem(RECENT_KEY) : null
    if (!raw) return []
    return JSON.parse(raw)
  } catch {
    return []
  }
}

export function saveRecentSearch(item) {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return
    const recents = getRecentSearches().filter((r) => r.text !== item.text && r.symbol !== item.symbol)
    recents.unshift({
      ...item,
      timestamp: Date.now(),
    })
    window.localStorage.setItem(RECENT_KEY, JSON.stringify(recents.slice(0, 8)))
  } catch {
    // Ignore storage quota errors
  }
}

export function clearRecentSearches() {
  try {
    if (typeof window !== 'undefined' && window.localStorage) {
      window.localStorage.removeItem(RECENT_KEY)
    }
  } catch {}
}

// ── NORMALIZATION HELPER ──────────────────────────────────────
/**
 * Strips punctuation, hyphens, underscores, dots, and whitespace to match canonical keys
 * (e.g. 'bajaj-auto', 'bajaj_auto', 'bajaj auto', 'bajajauto' -> 'bajajauto').
 */
export function normalizeQuery(str) {
  if (!str) return ''
  return String(str).toLowerCase().replace(/[^a-z0-9]/g, '')
}

/**
 * Returns a suitable icon and category tag for an asset type
 */
export function getAssetIcon(type) {
  switch (type) {
    case 'index': return '📊'
    case 'etf': return '📦'
    case 'commodity': return '🛢️'
    case 'crypto': return '₿'
    case 'currency': return '💱'
    case 'stock':
    default: return '🏢'
  }
}

// ── EXCHANGE RESOLUTION HELPER ────────────────────────────────
export function getSymbolExchange(symbol) {
  if (!symbol) return 'NSE'
  const clean = symbol.toUpperCase().trim()
  if (clean.startsWith('MCX:')) return 'MCX'
  if (clean.startsWith('CDS:') || clean.startsWith('FX:') || clean.startsWith('FOREX:')) return 'CDS'
  if (clean.startsWith('BSE:')) return 'BSE'
  if (clean.startsWith('CRYPTO:') || clean.startsWith('BINANCE:')) return 'CRYPTO'
  if (clean.startsWith('NSE:')) return 'NSE'

  const mcxSymbols = new Set([
    'GOLD', 'GOLDM', 'GOLDPETAL',
    'SILVER', 'SILVERM', 'SILVERMIC',
    'CRUDEOIL', 'CRUDEOILM', 'CRUDE', 'BRENT',
    'NATURALGAS', 'NATGASMINI', 'NATGAS',
    'COPPER', 'ZINC', 'ALUMINIUM', 'ALUMINUM', 'LEAD', 'COTTON',
  ])
  if (mcxSymbols.has(clean)) return 'MCX'

  const cdsSymbols = new Set(['USDINR', 'EURINR', 'GBPINR', 'JPYINR'])
  if (cdsSymbols.has(clean)) return 'CDS'

  const bseSymbols = new Set(['SENSEX', 'BANKEX'])
  if (bseSymbols.has(clean)) return 'BSE'

  const cryptoSymbols = new Set(['BTC', 'BITCOIN', 'BTCUSD', 'BTC-USD', 'BTCINR', 'ETH', 'ETHEREUM', 'SOL'])
  if (cryptoSymbols.has(clean)) return 'CRYPTO'

  const found = INDIAN_UNIVERSE.find((i) => i.symbol === clean)
  if (found) {
    if (found.exchange) return found.exchange
    if (found.type === 'commodity') return 'MCX'
    if (found.type === 'crypto') return 'CRYPTO'
    if (found.type === 'currency') return 'CDS'
    if (found.type === 'index' && (found.symbol === 'SENSEX' || found.symbol === 'BANKEX')) return 'BSE'
  }

  return 'NSE'
}

// Runtime cache for dynamically fetched stock profiles from backend sidecar (bounded LRU)
const _MAX_DYNAMIC_PROFILES = 500
const _DYNAMIC_PROFILE_CACHE = new Map()

/**
 * Fetch dynamic stock segment profile from backend sidecar
 */
export async function fetchStockProfile(rawSymbol) {
  if (!rawSymbol) return null
  const clean = String(rawSymbol)
    .toUpperCase()
    .replace(/_/g, '-')
    .replace(/^(NSE|BSE|MCX|CDS):/, '')
    .trim()
  if (_DYNAMIC_PROFILE_CACHE.has(clean)) {
    return _DYNAMIC_PROFILE_CACHE.get(clean)
  }
  try {
    const base = resolveSidecarBaseUrl()
    const res = await fetch(`${base}/api/v1/market/stock-profile/${encodeURIComponent(clean)}`)
    if (!res.ok) return null
    const json = await res.json()
    if (json?.status === 'success' && json?.data) {
      const data = json.data
      const profile = {
        symbol: data.symbol,
        name: data.company_name || data.symbol,
        sector: data.sector_name || data.industry || 'Equity',
        subIndustry: data.industry || data.sector_name,
        type: data.segment_type?.toLowerCase()?.includes('commodity') ? 'commodity' : 'stock',
        capTier: data.cap_tier,
        lotSize: null,
        isFO: !!data.is_fo,
        exchange: data.exchange || 'NSE',
        aliases: [data.symbol.toLowerCase(), (data.company_name || '').toLowerCase()],
      }
      if (_DYNAMIC_PROFILE_CACHE.has(clean)) {
        _DYNAMIC_PROFILE_CACHE.delete(clean)
      }
      _DYNAMIC_PROFILE_CACHE.set(clean, profile)
      while (_DYNAMIC_PROFILE_CACHE.size > _MAX_DYNAMIC_PROFILES) {
        const oldestKey = _DYNAMIC_PROFILE_CACHE.keys().next().value
        _DYNAMIC_PROFILE_CACHE.delete(oldestKey)
      }
      if (!INDIAN_UNIVERSE.some((i) => i.symbol === clean) && INDIAN_UNIVERSE.length < 1500) {
        INDIAN_UNIVERSE.push(profile)
      }
      return profile
    }
  } catch (_err) {
    // Graceful fallback
  }
  return null
}

// ── CANONICAL INSTRUMENT RESOLVER (SINGLE SOURCE OF TRUTH) ─────
export function resolveInstrument(rawSymbol, rawExchange = null) {
  if (!rawSymbol) {
    return {
      symbol: '',
      exchange: rawExchange || 'NSE',
      formatted: '',
      prefixKey: '',
      type: 'equity',
      name: '',
      sector: 'Equity',
      lotSize: null,
    }
  }

  let sym = String(rawSymbol).toUpperCase().trim()
  let exch = rawExchange ? String(rawExchange).toUpperCase().trim() : null

  if (sym.includes(':')) {
    const [prefix, s] = sym.split(':')
    exch = prefix.toUpperCase().trim()
    sym = s.toUpperCase().trim()
  }

  if (!exch || exch === 'NSE') {
    exch = getSymbolExchange(sym)
  }

  const cleanSymbol = sym.replace(/_/g, '-')
  const lookupSymbol = cleanSymbol === 'NIFTY' ? 'NIFTY50' : cleanSymbol
  let found = INDIAN_UNIVERSE.find((i) => i.symbol === cleanSymbol || i.symbol === lookupSymbol)
  if (!found && _DYNAMIC_PROFILE_CACHE.has(cleanSymbol)) {
    found = _DYNAMIC_PROFILE_CACHE.get(cleanSymbol)
  }

  // If not found in static universe, trigger background fetch for next rendering cycle
  if (!found && typeof window !== 'undefined' && cleanSymbol.length >= 2) {
    fetchStockProfile(cleanSymbol).catch(() => {})
  }

  const itemType = found?.type || (exch === 'MCX' ? 'commodity' : exch === 'CDS' ? 'currency' : 'equity')

  return {
    symbol: cleanSymbol,
    exchange: exch,
    formatted: `${cleanSymbol} ${exch}`,
    prefixKey: `${exch}:${cleanSymbol}`,
    type: itemType,
    name: found?.name || cleanSymbol,
    sector: found?.sector || (exch === 'MCX' ? 'Commodities' : exch === 'CDS' ? 'Forex' : 'Equity'),
    lotSize: found?.lotSize ?? null,
    isFO: Boolean(found?.isFO),
  }
}

export async function resolveInstrumentAsync(rawSymbol, rawExchange = null) {
  const syncRes = resolveInstrument(rawSymbol, rawExchange)
  if (syncRes.sector === 'Equity' && syncRes.symbol) {
    const profile = await fetchStockProfile(syncRes.symbol)
    if (profile) {
      return resolveInstrument(rawSymbol, rawExchange)
    }
  }
  return syncRes
}

// ── HIGH-PERFORMANCE FUZZY SEARCH MATCHING WITH CATEGORIES ────
export function fuzzySearchUniverse(query, activeSymbol = null, limit = 12, categoryFilter = 'all') {
  const rawClean = (query || '').trim().toLowerCase()
  const normQuery = normalizeQuery(rawClean)

  // 1. If query is empty, return category items if filtered, or Recent Searches + Top Actions if 'all'
  if (!rawClean) {
    if (categoryFilter === 'all') {
      const recents = getRecentSearches().map((r) => ({ ...r, category: 'recent' }))
      const defaultActions = [
        { type: 'command', text: 'scanner', label: '🎯 Inflection & Multibagger Radar', icon: '🎯', category: 'action' },
        { type: 'command', text: activeSymbol ? `analyze ${activeSymbol}` : 'brief', label: activeSymbol ? `⚡ AI Multi-Agent (${activeSymbol})` : '🌅 Morning Market Brief', icon: '⚡', category: 'action' },
        { type: 'command', text: activeSymbol ? `council breakout ${activeSymbol}` : 'radar', label: activeSymbol ? `🚀 Breakout Council (${activeSymbol})` : '🎯 Top 10 High-Conviction Radar', icon: '🚀', category: 'action' },
        { type: 'command', text: activeSymbol ? `multibagger ${activeSymbol}` : 'whales', label: activeSymbol ? `💎 Minervini Stage 2 (${activeSymbol})` : '🐋 Marquee Whale Flows', icon: '💎', category: 'action' },
        { type: 'command', text: activeSymbol ? `forensic ${activeSymbol}` : 'flows', label: activeSymbol ? `🛡️ Forensic Audit (${activeSymbol})` : '🌊 FII / DII Institutional Flows', icon: '🛡️', category: 'action' },
        { type: 'command', text: activeSymbol ? `structure ${activeSymbol}` : 'accuracy', label: activeSymbol ? `🏛️ SMC Order Blocks (${activeSymbol})` : '🏆 AI Persona Accuracy Matrix', icon: '🏛️', category: 'action' },
      ]

      return [...recents, ...defaultActions].slice(0, limit)
    }

    if (['stock', 'index', 'etf', 'commodity', 'currency', 'crypto', 'symbols'].includes(categoryFilter)) {
      const filtered = INDIAN_UNIVERSE.filter((item) => {
        if (categoryFilter === 'symbols') return true
        return item.type === categoryFilter
      }).map((item) => {
        const exch = item.exchange || getSymbolExchange(item.symbol)
        return {
          type: 'symbol',
          symbol: item.symbol,
          name: item.name,
          sector: item.sector,
          subIndustry: item.subIndustry,
          stockType: item.type,
          exchange: exch,
          capTier: item.capTier,
          lotSize: item.lotSize,
          isFO: item.isFO,
          category: item.type,
          icon: getAssetIcon(item.type),
          command: `analyze ${item.symbol}${exch !== 'NSE' ? ' ' + exch : ''}`,
          score: 100,
        }
      })
      return filtered.slice(0, limit)
    }

    if (categoryFilter === 'council') {
      const targetSym = activeSymbol || 'BAJAJ-AUTO'
      return COUNCIL_REGISTRY.map((c) => ({
        type: 'council',
        id: c.id,
        name: c.name,
        desc: c.desc,
        icon: c.icon,
        category: 'council',
        command: `council ${c.id} ${targetSym}`,
        label: `${c.name} (${targetSym})`,
        score: 100,
      })).slice(0, limit)
    }

    if (categoryFilter === 'persona') {
      const targetSym = activeSymbol || 'BAJAJ-AUTO'
      return PERSONA_REGISTRY.map((p) => ({
        type: 'persona',
        id: p.id,
        name: p.name,
        style: p.style,
        icon: p.icon,
        category: 'persona',
        command: `persona ${p.id} ${targetSym}`,
        label: `${p.name} • ${p.style}`,
        score: 100,
      })).slice(0, limit)
    }

    if (categoryFilter === 'command') {
      return QUANT_COMMANDS.map((cmd) => {
        let finalCmd = cmd.cmd
        if (cmd.usage.includes('[SYMBOL]')) {
          finalCmd = `${cmd.cmd} ${activeSymbol || 'BAJAJ-AUTO'}`
        }
        return {
          type: 'command',
          cmd: cmd.cmd,
          label: cmd.label,
          desc: cmd.desc,
          usage: cmd.usage,
          icon: cmd.icon,
          category: 'command',
          command: finalCmd,
          score: 100,
        }
      }).slice(0, limit)
    }
  }

  const results = []

  // 2. Search Symbols (Stocks, Indices, ETFs, Commodities, Currencies)
  if (categoryFilter === 'all' || ['stock', 'index', 'etf', 'commodity', 'currency', 'crypto', 'symbols'].includes(categoryFilter)) {
    for (const item of INDIAN_UNIVERSE) {
      if (categoryFilter !== 'all' && categoryFilter !== 'symbols' && item.type !== categoryFilter) {
        continue
      }

      const symLower = item.symbol.toLowerCase()
      const symNorm = normalizeQuery(item.symbol)
      const nameLower = item.name.toLowerCase()
      const sectorLower = (item.sector || '').toLowerCase()
      const subLower = (item.subIndustry || '').toLowerCase()
      const aliases = item.aliases || []

      // Scoring
      let score = 0

      // Exact symbol matches
      if (symLower === rawClean || symNorm === normQuery) {
        score = 200
      } else if (symLower.startsWith(rawClean) || symNorm.startsWith(normQuery)) {
        score = 120
      } else if (symLower.includes(rawClean) || symNorm.includes(normQuery)) {
        score = 90
      }

      // Exact Alias match
      if (!score) {
        for (const alias of aliases) {
          const aLower = alias.toLowerCase()
          const aNorm = normalizeQuery(alias)
          if (aLower === rawClean || aNorm === normQuery) {
            score = 150
            break
          } else if (aLower.startsWith(rawClean) || aNorm.startsWith(normQuery)) {
            score = 100
            break
          } else if (aLower.includes(rawClean) || aNorm.includes(normQuery)) {
            score = 70
            break
          }
        }
      }

      // Name / Sector / Sub-industry match
      if (!score) {
        if (nameLower.includes(rawClean)) {
          score = 50
        } else if (sectorLower.includes(rawClean) || subLower.includes(rawClean)) {
          score = 30
        }
      }

      if (score > 0) {
        const exch = item.exchange || getSymbolExchange(item.symbol)
        results.push({
          type: 'symbol',
          symbol: item.symbol,
          name: item.name,
          sector: item.sector,
          subIndustry: item.subIndustry,
          stockType: item.type,
          exchange: exch,
          capTier: item.capTier,
          lotSize: item.lotSize,
          isFO: item.isFO,
          category: item.type,
          icon: getAssetIcon(item.type),
          command: `analyze ${item.symbol}${exch !== 'NSE' ? ' ' + exch : ''}`,
          score,
        })
      }
    }
  }

  // 3. Search Councils
  if (categoryFilter === 'all' || categoryFilter === 'council') {
    for (const council of COUNCIL_REGISTRY) {
      const idMatch = council.id.toLowerCase().includes(rawClean) || council.id.replace(/_/g, '').includes(normQuery)
      const nameMatch = council.name.toLowerCase().includes(rawClean)
      const descMatch = council.desc.toLowerCase().includes(rawClean)

      if (idMatch || nameMatch || descMatch || rawClean.startsWith('counc')) {
        const targetSym = activeSymbol || 'BAJAJ-AUTO'
        results.push({
          type: 'council',
          id: council.id,
          name: council.name,
          desc: council.desc,
          icon: council.icon,
          category: 'council',
          command: `council ${council.id} ${targetSym}`,
          label: `${council.name} (${targetSym})`,
          score: idMatch ? 95 : 45,
        })
      }
    }
  }

  // 4. Search Personas
  if (categoryFilter === 'all' || categoryFilter === 'persona') {
    for (const persona of PERSONA_REGISTRY) {
      const idMatch = persona.id.toLowerCase().includes(rawClean)
      const nameMatch = persona.name.toLowerCase().includes(rawClean)
      const styleMatch = persona.style.toLowerCase().includes(rawClean)

      if (idMatch || nameMatch || styleMatch || rawClean.startsWith('pers')) {
        const targetSym = activeSymbol || 'BAJAJ-AUTO'
        results.push({
          type: 'persona',
          id: persona.id,
          name: persona.name,
          style: persona.style,
          icon: persona.icon,
          category: 'persona',
          command: `persona ${persona.id} ${targetSym}`,
          label: `${persona.name} • ${persona.style}`,
          score: idMatch ? 95 : 40,
        })
      }
    }
  }

  // 5. Search Quant Commands
  if (categoryFilter === 'all' || categoryFilter === 'command') {
    for (const cmd of QUANT_COMMANDS) {
      const cmdMatch = cmd.cmd.toLowerCase().includes(rawClean)
      const labelMatch = cmd.label.toLowerCase().includes(rawClean)
      const descMatch = cmd.desc.toLowerCase().includes(rawClean)

      if (cmdMatch || labelMatch || descMatch) {
        let finalCmd = cmd.cmd
        if (cmd.usage.includes('[SYMBOL]')) {
          finalCmd = `${cmd.cmd} ${activeSymbol || 'BAJAJ-AUTO'}`
        }
        results.push({
          type: 'command',
          cmd: cmd.cmd,
          label: cmd.label,
          desc: cmd.desc,
          usage: cmd.usage,
          icon: cmd.icon,
          category: 'command',
          command: finalCmd,
          score: cmdMatch ? 85 : 35,
        })
      }
    }
  }

  // Sort by score descending and return top matches
  results.sort((a, b) => b.score - a.score)
  return results.slice(0, limit)
}
