#!/usr/bin/python3
"""Builds "Quiet Bridge Files.shortcut": the files of one note, as a zip.

Apple Notes hides PDFs from AppleScript but gives them to Shortcuts. Input: a
text file with a note's title. Only notes of exactly that title, in a folder
named Quiet, are used.

    /usr/bin/python3 build-shortcut.py <folder to put it in>
"""
import os
import plistlib
import subprocess
import sys
import tempfile

NAME = "Quiet Bridge Files"
INPUT = {"Type": "ExtensionInput"}
ITEM = {"Type": "Variable", "VariableName": "Repeat Item"}
actions = []


def uid(n):
    return "5B1D6E00-0000-4000-8000-%012d" % n


def add(kind, **parameters):
    actions.append({"WFWorkflowActionIdentifier": "is.workflow.actions." + kind,
                    "WFWorkflowActionParameters": parameters})


def token(value):
    return {"Value": value, "WFSerializationType": "WFTextTokenAttachment"}


def text(value):
    return {"Value": {"string": "\ufffc", "attachmentsByRange": {"{0, 1}": value}},
            "WFSerializationType": "WFTextTokenString"}


def output(n, name):
    return {"Type": "ActionOutput", "OutputUUID": uid(n), "OutputName": name}


def of_item(title, key):
    return dict(ITEM, Aggrandizements=[{"Type": "WFPropertyVariableAggrandizement",
                                        "PropertyName": title, "PropertyUserInfo": key}])


def when(group, value, equals):
    add("conditional", GroupingIdentifier=uid(group), WFControlFlowMode=0, WFCondition=4,
        WFInput={"Type": "Variable", "Variable": token(value)}, WFConditionalActionString=equals)


def end(kind, group):
    add(kind, GroupingIdentifier=uid(group), WFControlFlowMode=2)


add("detect.text", UUID=uid(1), WFInput=token(INPUT))
title = output(1, "Text")
# "contains" is the comparison that works for a name; the exact check comes below
add("filter.notes", UUID=uid(2),
    AppIntentDescriptor={"ActionRequiresAppInstallation": True, "AppIntentIdentifier": "NoteEntity",
                         "BundleIdentifier": "com.apple.Notes", "Name": "Notes", "TeamIdentifier": "0000000000"},
    WFContentItemFilter={"WFSerializationType": "WFContentPredicateTableTemplate", "Value": {
        "WFActionParameterFilterPrefix": 1, "WFContentPredicateBoundedDate": False,
        "WFActionParameterFilterTemplates": [{"Operator": 99, "Property": "Name", "Removable": True,
                                              "Values": {"String": text(title), "Unit": 4}}]}})
add("repeat.each", GroupingIdentifier=uid(10), WFControlFlowMode=0, WFInput=token(output(2, "Notes")))
add("gettext", UUID=uid(3), WFTextActionText=text(of_item("Folder", "folder")))
when(11, output(3, "Text"), "Quiet")
add("gettext", UUID=uid(4), WFTextActionText=text(of_item("Name", "name")))
when(12, output(4, "Text"), text(title))
add("appendvariable", WFVariableName="Files", WFInput=token(of_item("Attachments", "attachments")))
end("conditional", 12)
end("conditional", 11)
end("repeat.each", 10)
add("makezip", UUID=uid(5), WFZIPName="files", WFArchiveFormat=".zip",
    WFInput=token({"Type": "Variable", "VariableName": "Files"}))
add("output", WFOutput=text(output(5, "Archive")))

workflow = {
    "WFWorkflowActions": actions,
    "WFWorkflowClientVersion": "4018.0.4",
    "WFWorkflowMinimumClientVersion": 900,
    "WFWorkflowMinimumClientVersionString": "900",
    "WFWorkflowHasShortcutInputVariables": True,
    "WFWorkflowIcon": {"WFWorkflowIconGlyphNumber": 61704, "WFWorkflowIconStartColor": 1440408063},
    "WFWorkflowImportQuestions": [],
    "WFWorkflowInputContentItemClasses": ["WFGenericFileContentItem", "WFStringContentItem"],
    "WFWorkflowOutputContentItemClasses": ["WFGenericFileContentItem"],
    "WFWorkflowTypes": [],
}

with tempfile.TemporaryDirectory() as folder:
    plain = os.path.join(folder, NAME + ".shortcut")
    with open(plain, "wb") as file:
        plistlib.dump(workflow, file, fmt=plistlib.FMT_BINARY)
    # Signed for this Apple Account, whose identity is in the file: never commit it
    try:
        subprocess.run(["shortcuts", "sign", "--mode", "people-who-know-me", "--input", plain,
                        "--output", os.path.join(sys.argv[1], NAME + ".shortcut")],
                       check=True, timeout=60, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        sys.exit("macOS could not sign the shortcut. Check that you are signed in to iCloud.")
