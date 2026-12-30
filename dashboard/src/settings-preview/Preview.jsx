// Standalone design review. All interactions stay in local component state.
import React,{useState} from "react";
import {createRoot} from "react-dom/client";
import {Header} from "./Header";
import {SettingsForm} from "../Settings.jsx";
import {defaultStyle,parseSettings} from "../settingsData";
import {example} from "./example";
import "../styles.css";
import "../settings.css";

function Preview(){
  const [active,activate]=useState(defaultStyle);
  return <div className="app settings-page">
    <Header active={active} change={activate}/>
    <main id="settings">
      <SettingsForm data={parseSettings(example)} active={active} demo download={id=>"/src/settings-preview/"+id+".md"}/>
    </main>
  </div>
}
createRoot(document.getElementById("root")).render(<Preview/>);
