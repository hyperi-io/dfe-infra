/*
 * Project:      dfe-infra
 * File:         docs-site/src/theme/SearchPage/index.js
 * Purpose:      Give the search page's picker an entry for the main index, which
 *               holds every page outside the libraries.
 * Language:     JavaScript
 *
 * License:      BUSL-1.1
 * Copyright:    (c) 2026 HYPERI PTY LIMITED
 */
import React, {useEffect, useRef} from 'react';
import {useLocation} from '@docusaurus/router';
import SearchPage from '@theme-original/SearchPage';

export default function SearchPageWithMainIndex(props) {
  const page = useRef(null);
  const {search} = useLocation();
  // The plugin offers this entry only when one index holds every page.
  useEffect(() => {
    const picker = page.current?.querySelector('#context-selector');
    if (!picker) {
      return;
    }
    if (!picker.querySelector('option[value=""]')) {
      picker.prepend(new Option('DFE docs', ''));
    }
    picker.value = new URLSearchParams(search).get('ctx') || '';
  }, [search]);
  return (
    <div ref={page}>
      <SearchPage {...props} />
    </div>
  );
}
