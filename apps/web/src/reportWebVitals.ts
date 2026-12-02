const reportWebVitals = (onPerfEntry?: (entry: PerformanceEntry) => void) => {
  if (onPerfEntry && onPerfEntry instanceof Function) {
    // 在这里实现性能监控
    // import('web-vitals').then(({ getCLS, getFID, getFCP, getLCP, getTTFB }) => {
    //   getCLS(onPerfEntry);
    //   getFID(onPerfEntry);
    //   getFCP(onPerfEntry);
    //   getLCP(onPerfEntry);
    //   getTTFB(onPerfEntry);
    // });
  }
};

export default reportWebVitals;
